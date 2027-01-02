"""The command line: add and its checks, list, show, compare, delete, the person's-call guard, agents, down and up."""
import contextlib
import io
import json
import os
import sqlite3
import time
import unittest
from pathlib import Path
from unittest import mock
from minion_agents import board, cli, config, db, dispatcher, forms, routing, view
from tests.support import ECHO, OK, PY, Base


class FanOutTest(Base):
    """--to twice or more: one strict task per agent, and compare shows the answers together."""

    def cli(self, *args, stdin=None):
        env = mock.patch.dict(os.environ, {"MINION_AGENTS_DB": self.db_path})
        with env, contextlib.redirect_stdout(io.StringIO()) as out, mock.patch("sys.stdin", io.StringIO(stdin or "")):
            cli.main(list(args))
        return out.getvalue()

    def refused(self, *args):
        """What a refused command says: argparse writes to stderr, `need` puts it in the SystemExit."""
        with self.assertRaises(SystemExit) as stop, contextlib.redirect_stderr(io.StringIO()) as err, \
                mock.patch.dict(os.environ, {"MINION_AGENTS_DB": self.db_path}):
            cli.main(list(args))
        return err.getvalue() + str(stop.exception)

    def test_one_strict_task_per_agent_with_the_same_brief(self):
        ids = self.cli("add", "second opinion", "--body", "the brief", "--to", "alpha", "--to", "beta", "--to", "alpha").split()
        self.assertEqual(len(ids), 2)  # a repeated name counts once
        tasks = [db.get(self.conn, t) for t in ids]
        self.assertEqual([(t["assignee"], t["strict"], t["body"], t["fanout"]) for t in tasks],
                         [("alpha", 1, "the brief", ids[0]), ("beta", 1, "the brief", ids[0])])
        self.assertIn(("human", "fan-out"), self.kinds(ids[0]))
        self.dispatch({"alpha": ECHO, "beta": OK})
        self.assertEqual([self.status(t) for t in ids], ["done", "done"])
        text = self.cli("compare", ids[1])
        self.assertIn("second opinion  (2 tasks)", text)
        self.assertLess(text.index(ids[0]), text.index(ids[1]))
        self.assertIn("reply from a working agent", text)
        rows = json.loads(self.cli("compare", ids[0], "--json"))
        self.assertEqual([r["id"] for r in rows], ids)

    def test_fan_out_group_appears_all_at_once(self):
        other = db.connect(self.db_path)
        self.addCleanup(other.close)
        real_log = board.log

        def watch(conn, task_id, agent, kind, text=""):
            real_log(conn, task_id, agent, kind, text)
            if kind == "created":
                # Still inside the group's transaction: another reader must not see any of it yet.
                self.assertEqual(other.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0)

        with mock.patch.object(board, "log", side_effect=watch):
            ids = board.fan_out(self.conn, "second opinion", "the brief", ["alpha", "beta"])
        self.assertEqual(other.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 2)
        self.assertEqual([db.get(other, t)["fanout"] for t in ids], [ids[0], ids[0]])

    def test_fan_out_crash_leaves_no_half_group(self):
        real_draw = board.new_task_id
        draws = []

        def draw(t=None):
            draws.append(t)
            if len(draws) == 2:
                raise RuntimeError("crash between the tasks")
            return real_draw(t)

        with mock.patch.object(board, "new_task_id", side_effect=draw):
            with self.assertRaises(RuntimeError):
                board.fan_out(self.conn, "second opinion", "the brief", ["alpha", "beta"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], 0)

    def test_compare_on_a_lone_task_shows_just_it(self):
        t = self.cli("add", "alone", "--to", "alpha").strip()
        self.assertIsNone(db.get(self.conn, t)["fanout"])
        self.assertIn("(1 task)", self.cli("compare", t))
        self.assertIn("no task", self.refused("compare", "t_nope"))

    def test_fan_out_cannot_follow(self):
        first = board.add(self.conn, "first", to="alpha")
        self.assertIn("one --to", self.refused("add", "x", "--follow", first, "--to", "alpha", "--to", "beta"))

    def test_edit_needs_a_folder(self):
        self.assertIn("needs a folder", self.refused("add", "x", "--edit"))
        self.assertIn("needs a folder", self.refused("add", "x", "--commit"))
        first = board.add(self.conn, "first", to="alpha", cwd=self.tmp.name)
        self.cli("add", "x", "--edit", "--follow", first)  # a follow-up inherits the folder
        self.assertIn("needs a folder", forms.add_from_answers(self.conn, {"title": "x", "level": "e"})[1])

    def test_fill_replaces_placeholders_and_refuses_leftovers(self):
        brief = Path(self.tmp.name) / "brief.md"
        brief.write_text("Review {PR_URL} for {TICKET}.\nContext: {CONTEXT}\nKeep {not_a_placeholder}.")
        ctx = Path(self.tmp.name) / "ctx.txt"
        ctx.write_text("from a file\n")
        err = self.refused("add", "x", "--body-file", str(brief), "--fill", "PR_URL=http://p")
        self.assertIn("{CONTEXT}", err); self.assertIn("{TICKET}", err); self.assertNotIn("PR_URL", err)
        t = self.cli("add", "x", "--body-file", str(brief), "--fill", "PR_URL=http://p", "--fill", "TICKET=ABC-1",
                     "--fill", f"CONTEXT=@{ctx}").strip()
        self.assertEqual(db.get(self.conn, t)["body"],
                         "Review http://p for ABC-1.\nContext: from a file\nKeep {not_a_placeholder}.")
        self.assertIn("KEY=VALUE", self.refused("add", "x", "--body", "{A}", "--fill", "lower=1"))
        self.assertIn("No such file", self.refused("add", "x", "--body", "{A}", "--fill", "A=@/no/such"))
        t = self.cli("add", "x", "--body", "no braces", "--fill", "UNUSED=1").strip()  # an extra fill is harmless
        self.assertEqual(db.get(self.conn, t)["body"], "no braces")

    def test_a_filled_value_may_hold_braces_of_its_own(self):
        brief = Path(self.tmp.name) / "brief.md"
        brief.write_text("Review this script:\n{SCRIPT}\nfor {TICKET}.")
        script = Path(self.tmp.name) / "deploy.sh"
        script.write_text('echo "${HOME}/bin" {A} {TICKET}\n')
        t = self.cli("add", "x", "--body-file", str(brief), "--fill", f"SCRIPT=@{script}", "--fill", "TICKET=ABC-1").strip()
        self.assertEqual(db.get(self.conn, t)["body"],
                         'Review this script:\necho "${HOME}/bin" {A} {TICKET}\nfor ABC-1.')  # the value goes in as it is
        err = self.refused("add", "x", "--body-file", str(brief), "--fill", f"SCRIPT=@{script}")
        self.assertIn("{TICKET}", err); self.assertNotIn("{A}", err); self.assertNotIn("{HOME}", err)

    def test_old_board_gains_the_fanout_column(self):
        path = Path(self.tmp.name) / "old.db"
        old = sqlite3.connect(path)
        old.executescript(db.SCHEMA.replace("    fanout        TEXT,\n", ""))
        old.close()
        conn = db.connect(str(path))
        self.addCleanup(conn.close)
        self.assertIn("fanout", {c["name"] for c in conn.execute("PRAGMA table_info(tasks)")})
        self.assertEqual(len(board.siblings(conn, board.add(conn, "x"))), 1)


class BodyFileTest(Base):
    def add(self, *args, stdin=None):
        env = mock.patch.dict(os.environ, {"MINION_AGENTS_DB": self.db_path})
        with env, contextlib.redirect_stdout(io.StringIO()) as out, \
                mock.patch("sys.stdin", io.StringIO(stdin or "")):
            cli.main(["add", "titled", *args])
        return db.get(self.conn, out.getvalue().strip())

    def test_brief_from_a_file_and_from_stdin(self):
        path = Path(self.tmp.name) / "brief.md"
        path.write_text("Goal: read it.\n\nDone = a list.\n")
        self.assertEqual(self.add("--body-file", str(path))["body"], "Goal: read it.\n\nDone = a list.")
        self.assertEqual(self.add("--body-file", "-", stdin="from stdin\n")["body"], "from stdin")

    def test_body_file_refusals(self):
        empty = Path(self.tmp.name) / "empty.md"
        empty.write_text("  \n")
        for args in (["--body-file", "/no/such/file"], ["--body-file", str(empty)],
                     ["--body", "x", "--body-file", str(empty)]):
            with self.subTest(args=args), self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                self.add(*args)

    def test_prepare_brief_reads_and_fills_before_the_board(self):
        path = Path(self.tmp.name) / "brief.md"
        path.write_text("Review {PR_URL}.\n")
        p = cli.build_parser()
        a = p.parse_args(["add", "x", "--body-file", str(path), "--fill", "PR_URL=http://p"])
        cli.prepare_brief(a, p)
        self.assertEqual(a.body, "Review http://p.")
        a = p.parse_args(["add", "x", "--body", "still {LEFT}", "--fill", "OTHER=1"])
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()) as err:
            cli.prepare_brief(a, p)
        self.assertIn("{LEFT}", err.getvalue())


class ListByDateTest(Base):
    """minion-agents list --since / --until pick tasks by when they last changed."""

    def run_list(self, *args):
        with mock.patch.dict(os.environ, {"MINION_AGENTS_DB": self.db_path}), contextlib.redirect_stdout(io.StringIO()) as out:
            cli.main(["list", *args])
        return out.getvalue()

    def test_dates_select_by_last_change_and_include_done_tasks(self):
        old = board.add(self.conn, "old and done")
        board.claim(self.conn, old, "alpha"); board.done(self.conn, old, "alpha", "ok")
        self.conn.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (time.mktime((2026, 10, 5, 9, 0, 0, 0, 0, -1)), old))
        recent = board.add(self.conn, "recent and done")
        board.claim(self.conn, recent, "alpha"); board.done(self.conn, recent, "alpha", "ok")
        self.conn.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (time.mktime((2026, 10, 6, 23, 59, 0, 0, 0, -1)), recent))
        open_task = board.add(self.conn, "open")
        self.conn.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (time.mktime((2026, 10, 7, 0, 0, 0, 0, 0, -1)), open_task))
        day = self.run_list("--since", "2026-10-06", "--until", "2026-10-06")
        self.assertIn(recent, day)
        self.assertNotIn(old, day)
        self.assertNotIn(open_task, day)  # changed at the very start of the next day
        since = self.run_list("--since", "2026-10-06")
        self.assertIn(recent, since); self.assertIn(open_task, since); self.assertNotIn(old, since)
        until = self.run_list("--until", "2026-10-05 10:00")
        self.assertEqual(until.count("t_"), 1); self.assertIn(old, until)
        rows = json.loads(self.run_list("--since", "2026-10-05", "--until", "2026-10-07", "--json"))
        self.assertEqual([r["id"] for r in rows], [old, recent, open_task])
        self.assertEqual(self.run_list().count("t_"), 1)  # without dates, done tasks stay hidden

    def test_bad_dates_are_refused(self):
        for args in (["--since", "yesterday"], ["--since", "2026-10-07", "--until", "2026-10-06"]):
            with self.subTest(args=args), self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()), \
                    mock.patch.dict(os.environ, {"MINION_AGENTS_DB": self.db_path}):
                cli.main(["list", *args])

    def test_list_tasks_query_picks_by_last_change(self):
        old = board.add(self.conn, "old and done")
        board.claim(self.conn, old, "alpha"); board.done(self.conn, old, "alpha", "ok")
        self.conn.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (time.mktime((2026, 10, 5, 9, 0, 0, 0, 0, -1)), old))
        open_task = board.add(self.conn, "open")
        self.assertEqual([t["id"] for t in view.list_tasks(self.conn)], [open_task])
        self.assertEqual([t["id"] for t in view.list_tasks(self.conn, show_all=True)], [old, open_task])
        day = view.list_tasks(self.conn, since=time.mktime((2026, 10, 5, 0, 0, 0, 0, 0, -1)),
                              until=time.mktime((2026, 10, 6, 0, 0, 0, 0, 0, -1)))
        self.assertEqual([t["id"] for t in day], [old])  # a date range includes done tasks


class DispatchedRunTest(Base):
    """Inside a run the dispatcher started, the board refuses what is a person's call."""

    def setUp(self):
        super().setUp()
        self.folder = Path(self.tmp.name) / "work"
        self.folder.mkdir()
        self.task = board.add(self.conn, "the running task", to="alpha", cwd=str(self.folder), edit=True)
        patcher = mock.patch.dict(os.environ, {"MINION_AGENTS_DB": self.db_path, dispatcher.RUN_VAR: self.task})
        patcher.start()
        self.addCleanup(patcher.stop)

    def cli(self, *args):
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            cli.main(list(args))
        return out.getvalue(), err.getvalue()

    def refused(self, *args):
        with self.assertRaises(SystemExit) as stop, contextlib.redirect_stderr(io.StringIO()):
            cli.main(list(args))
        return str(stop.exception)

    def test_the_agent_gets_the_task_id_in_its_environment(self):
        show = {"cmd": [PY, "-c", f"import os; print(os.environ['{dispatcher.RUN_VAR}'])"]}
        t = board.add(self.conn, "who am I", to="beta")
        with mock.patch.dict(os.environ, {dispatcher.RUN_VAR: ""}):
            self.dispatch({"beta": show})
        self.assertEqual(db.get(self.conn, t)["result"], t)

    def test_a_persons_calls_are_refused_inside_a_run(self):
        held = board.add(self.conn, "post it", hold=True)
        blocked = board.add(self.conn, "stuck")
        self.conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = ?", (blocked,))
        for args in (["ok", held], ["reopen", blocked], ["cancel", held], ["down", "alpha"], ["up", "alpha"], ["init"]):
            message = self.refused(*args)
            self.assertIn("person's call", message)
            self.assertIn(self.task, message)
        self.assertEqual(db.get(self.conn, held)["held"], 1)
        self.assertEqual(self.status(blocked), "blocked")

    def test_read_tasks_notes_and_results_still_work(self):
        out, _ = self.cli("add", "look at this", "--to", "beta", "--cwd", "/anywhere")
        self.assertEqual(db.get(self.conn, out.strip())["held"], 0)
        self.cli("note", self.task, "--as", "alpha", "halfway")
        self.assertIn(("alpha", "note"), self.kinds(self.task))

    def test_an_edit_task_is_held_and_kept_to_the_runs_folder(self):
        sub = self.folder / "sub"
        sub.mkdir()
        out, err = self.cli("add", "fix it", "--edit", "--cwd", str(sub))
        task = db.get(self.conn, out.strip())
        self.assertEqual((task["held"], task["edit"]), (1, 1))
        self.assertIn("waits for `minion-agents ok`", err)
        out, _ = self.cli("add", "fix it, already held", "--commit", "--cwd", str(self.folder), "--hold")
        self.assertEqual(db.get(self.conn, out.strip())["held"], 1)
        elsewhere = Path(self.tmp.name) / "elsewhere"
        elsewhere.mkdir()
        self.assertIn("must stay in that task's folder", self.refused("add", "x", "--edit", "--cwd", str(elsewhere)))
        self.assertIn("must stay in that task's folder", self.refused("add", "x", "--edit", "--cwd", str(self.folder.parent)))
        earlier = board.add(self.conn, "earlier", to="alpha", cwd=str(elsewhere))
        self.assertIn("must stay", self.refused("add", "x", "--edit", "--follow", earlier))  # the folder comes with --follow

    def test_a_run_without_a_folder_may_not_add_edit_tasks(self):
        bare = board.add(self.conn, "no folder", to="alpha")
        with mock.patch.dict(os.environ, {dispatcher.RUN_VAR: bare}):
            self.assertIn("must stay in that task's folder", self.refused("add", "x", "--edit", "--cwd", str(self.folder)))

    def test_outside_a_run_nothing_changes(self):
        with mock.patch.dict(os.environ, {dispatcher.RUN_VAR: ""}):
            del os.environ[dispatcher.RUN_VAR]
            out, err = self.cli("add", "fix it", "--edit", "--cwd", str(Path(self.tmp.name) / "anywhere"))
            self.assertEqual(db.get(self.conn, out.strip())["held"], 0)
            self.assertEqual(err, "")
            held = board.add(self.conn, "post it", hold=True)
            self.cli("ok", held)
            self.assertEqual(db.get(self.conn, held)["held"], 0)


class NewTaskRulesTest(Base):
    """board.check_new_task: the rules both front ends share, and the folder stored expanded and absolute."""

    def cli(self, *args):
        with mock.patch.dict(os.environ, {"MINION_AGENTS_DB": self.db_path}), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            cli.main(list(args))
        return out.getvalue().strip()

    def refused(self, *args):
        with self.assertRaises(SystemExit) as stop, contextlib.redirect_stderr(io.StringIO()):
            cli.main(list(args))
        return str(stop.exception)

    def test_strict_needs_an_agent_in_both_front_ends(self):
        with self.assertRaises(ValueError):
            board.check_new_task(self.conn, strict=True)
        self.assertIn("strict needs an agent", self.refused("add", "x", "--strict"))
        self.assertIn("strict needs an agent", forms.add_from_answers(self.conn, {"title": "x", "strict": True})[1])
        first = board.add(self.conn, "first", to="alpha")
        self.assertIsNone(board.check_new_task(self.conn, strict=True, follows=first))
        self.assertTrue(self.cli("add", "x", "--strict", "--follow", first))

    def test_edit_needs_a_folder_in_both_front_ends(self):
        for kwargs in ({"edit": True}, {"commit": True}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                board.check_new_task(self.conn, **kwargs)
        self.assertIn("needs a folder", self.refused("add", "x", "--edit"))
        self.assertIn("needs a folder", forms.add_from_answers(self.conn, {"title": "x", "level": "c"})[1])
        first = board.add(self.conn, "first", to="alpha", cwd=self.tmp.name)
        self.assertEqual(board.check_new_task(self.conn, commit=True, follows=first), self.tmp.name)

    def test_a_missing_follows_task_is_refused_by_the_shared_check(self):
        with self.assertRaises(ValueError):
            board.check_new_task(self.conn, follows="t_missing")
        self.assertIn("no task t_missing", self.refused("add", "x", "--follow", "t_missing"))

    def test_folder_is_stored_expanded_and_absolute(self):
        proj = Path(self.tmp.name) / "proj"
        proj.mkdir()
        # expanduser reads USERPROFILE on Windows and HOME elsewhere, so patch both.
        # Compare real, case-folded paths: the temp folder may be a symlink or an
        # 8.3 short name, and Windows paths are case-insensitive.
        want = os.path.normcase(os.path.realpath(str(proj)))

        def stored(task_id):
            return os.path.normcase(os.path.realpath(db.get(self.conn, task_id)["cwd"]))

        with mock.patch.dict(os.environ, {"HOME": self.tmp.name, "USERPROFILE": self.tmp.name}):
            t = self.cli("add", "tilde", "--cwd", "~/proj")
            self.assertEqual(stored(t), want)
            t, _ = forms.add_from_answers(self.conn, {"title": "form", "level": "e", "cwd": "~/proj"})
            self.assertEqual(stored(t), want)
        here = os.getcwd()
        os.chdir(self.tmp.name)  # a real change of folder: on Windows abspath does not go through os.getcwd
        self.addCleanup(os.chdir, here)
        t = self.cli("add", "relative", "--cwd", "proj")
        self.assertEqual(stored(t), want)
        first = board.add(self.conn, "first", to="alpha", cwd="proj")
        t = self.cli("add", "follow", "--follow", first)  # the inherited folder is made absolute too
        self.assertEqual(stored(t), want)
        os.chdir(here)
        self.assertIsNone(board.check_new_task(self.conn))


class ConfigFileTest(Base):
    """dispatch and the CLI read agents.json through config.load_config: a bad file is refused with a message."""

    def setUp(self):
        super().setUp()
        self.path = Path(self.tmp.name) / "agents.json"
        patcher = mock.patch.dict(os.environ, {"MINION_AGENTS_DB": self.db_path, "MINION_AGENTS_AGENTS": str(self.path)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_dispatch_refuses_a_bad_file_instead_of_crashing(self):
        t = board.add(self.conn, "x", to="alpha")
        cases = (({"alpha": {}}, 'needs a "cmd" list'),
                 ({"alpha": "not an object"}, 'needs a "cmd" list'),
                 ({"alpha": {"cmd": [PY, "-c", "pass"], "parallel": "2"}}, "parallel must be a whole number"),
                 ({"alpha": {"cmd": [PY, "-c", "pass"], "timeout": "600"}}, "timeout must be a number"))
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.path.write_text(json.dumps(raw))
                with self.assertRaises(config.ConfigError) as stop:
                    dispatcher.dispatch(self.conn, timeout=30, say=lambda l: None)
                self.assertIn(expected, str(stop.exception))
        self.assertEqual(self.status(t), "ready")  # nothing ran and nothing was claimed

    def test_the_cli_turns_a_bad_file_into_an_exit_message(self):
        self.path.write_text(json.dumps({"alpha": {"cmd": [PY, "-c", "pass"], "parallel": "2"}}))
        with self.assertRaises(SystemExit) as stop, contextlib.redirect_stderr(io.StringIO()):
            cli.main(["agents"])
        self.assertIn("parallel must be a whole number", str(stop.exception))

    def test_add_edit_without_an_agents_file_still_works(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            cli.main(["add", "x", "--edit", "--cwd", self.tmp.name])  # no file yet: any folder goes
        self.assertTrue(out.getvalue().strip())


class AgentsCommandTest(Base):
    def test_shows_parallel_per_agent(self):
        path = Path(self.tmp.name) / "agents.json"
        path.write_text('{"alpha": {"cmd": ["x"], "cmd_edit": ["x"], "parallel": 3}, "beta": {"cmd": ["x"]}}')
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"MINION_AGENTS_DB": self.db_path, "MINION_AGENTS_AGENTS": str(path)}), \
                contextlib.redirect_stdout(out):
            cli.main(["agents"])
        lines = out.getvalue().splitlines()
        self.assertRegex(lines[0], r"^alpha\s+read\+edit\s+parallel 3\s+up$")
        self.assertRegex(lines[1], r"^beta\s+read only\s+parallel 1\s+up$")

    def test_shows_a_resting_agent_and_expanded_commands(self):
        path = Path(self.tmp.name) / "agents.json"
        path.write_text('{"alpha": {"cmd": ["x", "--flag"], "cmd_edit": ["y"]}}')
        routing.set_down(self.conn, "alpha", 30, "You've hit your usage limit")
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"MINION_AGENTS_DB": self.db_path, "MINION_AGENTS_AGENTS": str(path)}), \
                contextlib.redirect_stdout(out):
            cli.main(["agents", "--expanded"])
        text = out.getvalue()
        self.assertIn("down until", text)
        self.assertIn("You've hit your usage limit", text)
        self.assertIn("  cmd: x --flag", text)
        self.assertIn("  cmd_edit: y", text)


class DownUpTest(Base):
    def setUp(self):
        super().setUp()
        self.agents_file = Path(self.tmp.name) / "agents.json"
        self.agents_file.write_text('{"alpha": {"cmd": ["x"]}}')
        self.env = {"MINION_AGENTS_DB": self.db_path, "MINION_AGENTS_AGENTS": str(self.agents_file)}

    def refused(self, *args):
        with mock.patch.dict(os.environ, self.env), self.assertRaises(SystemExit) as stop:
            cli.main(list(args))
        return str(stop.exception.code)

    def test_down_takes_only_a_configured_agent(self):
        self.assertIn("not an agent in agents.json", self.refused("down", "typo"))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM agents").fetchone()[0], 0)
        with mock.patch.dict(os.environ, self.env):
            cli.main(["down", "alpha", "--minutes", "5"])
        self.assertFalse(routing.is_up(self.conn, "alpha"))

    def test_down_takes_minutes_the_board_can_show(self):
        # `down alpha --minutes inf` was kept, and then status, agents and the UI ended with an OverflowError.
        for minutes in ("inf", "nan", "0", "-5", "1e308", "1e18", "100001"):  # 1e308 is inf in seconds
            err = io.StringIO()
            with self.subTest(minutes=minutes), mock.patch.dict(os.environ, self.env), \
                    self.assertRaises(SystemExit) as stop, contextlib.redirect_stderr(err):
                cli.main(["down", "alpha", "--minutes", minutes])
            self.assertEqual(stop.exception.code, 2)
            self.assertIn("--minutes must be", err.getvalue())
        self.assertTrue(routing.is_up(self.conn, "alpha"))
        with mock.patch.dict(os.environ, self.env), contextlib.redirect_stdout(io.StringIO()) as out:
            cli.main(["down", "alpha", "--minutes", "100000"])  # the longest the UI takes too
            cli.main(["status"])
            cli.main(["agents"])
        self.assertIn("alpha", out.getvalue())

    def test_up_clears_a_rest_row_even_for_a_name_not_in_agents_json(self):
        routing.set_down(self.conn, "gone", 60, "removed from agents.json")
        with mock.patch.dict(os.environ, self.env):
            cli.main(["up", "gone"])
        self.assertTrue(routing.is_up(self.conn, "gone"))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM agents").fetchone()[0], 0)
        self.assertIn("has no rest row", self.refused("up", "typo"))


class CliCommandsTest(Base):
    """The commands an agent or person runs by hand, each through its own function in cli."""

    def cli(self, *args):
        env = mock.patch.dict(os.environ, {"MINION_AGENTS_DB": self.db_path})
        with env, contextlib.redirect_stdout(io.StringIO()) as out:
            cli.main(list(args))
        return out.getvalue()

    def refused(self, *args):
        with self.assertRaises(SystemExit) as stop, contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.dict(os.environ, {"MINION_AGENTS_DB": self.db_path}):
            cli.main(list(args))
        return str(stop.exception)

    def test_a_claim_time_must_be_a_number_of_seconds_above_0(self):
        # SQLite keeps nan as NULL, and a running task without a claim time ends list, status and the UI for everyone.
        t = board.add(self.conn, "by hand")
        held = board.add(self.conn, "held by alpha")
        token = board.claim(self.conn, held, "alpha")
        for ttl in ("nan", "inf", "0", "-5", "1e19"):  # 1e19 is no date, so the approval of an edit task could not hold it
            for command in (["claim", t], ["next"], ["beat", held, "--token", token]):
                err = io.StringIO()
                with self.subTest(ttl=ttl, command=command[0]), self.assertRaises(SystemExit) as stop, \
                        contextlib.redirect_stderr(err), mock.patch.dict(os.environ, {"MINION_AGENTS_DB": self.db_path}):
                    cli.main([*command, "--as", "alpha", "--ttl", ttl])
                self.assertEqual(stop.exception.code, 2)
                self.assertIn("--ttl must be", err.getvalue())
        self.assertEqual(self.status(t), "ready")
        self.assertIn("by hand", self.cli("list"))
        self.assertIn("held by alpha", self.cli("status"))

    def test_a_run_time_must_be_one_python_can_wait_for(self):
        # With 0, or with more than 24.8 days, every run failed and the tasks were blocked.
        t = board.add(self.conn, "x")
        for seconds in ("0", "-5", "2000001", "10000000000000000000"):
            err = io.StringIO()
            with self.subTest(seconds=seconds), self.assertRaises(SystemExit) as stop, \
                    contextlib.redirect_stderr(err), mock.patch.dict(os.environ, {"MINION_AGENTS_DB": self.db_path}):
                cli.main(["dispatch", "--timeout", seconds])
            self.assertEqual(stop.exception.code, 2)
            self.assertIn("--timeout must be", err.getvalue())
        self.assertEqual(self.status(t), "ready")

    def test_claim_note_beat_done_with_a_token(self):
        t = board.add(self.conn, "by hand")
        out = self.cli("claim", t, "--as", "alpha")
        self.assertIn(f"claimed {t} as alpha, token ", out)
        token = out.split("token ")[1].strip()
        self.cli("note", t, "--as", "alpha", "halfway")
        self.cli("beat", t, "--as", "alpha", "--token", token)
        self.cli("done", t, "--as", "alpha", "--result", "finished", "--token", token)
        self.assertEqual((self.status(t), db.get(self.conn, t)["result"]), ("done", "finished"))
        self.assertIn(("alpha", "note"), self.kinds(t))
        self.assertIn("does not hold", self.refused("beat", t, "--as", "alpha"))
        self.assertIn("does not hold", self.refused("done", t, "--as", "alpha", "--result", "late"))
        self.assertIn("no task", self.refused("note", "t_nope", "--as", "alpha", "text"))

    def test_next_prints_the_task_and_a_token(self):
        t = board.add(self.conn, "oldest")
        out = self.cli("next", "--as", "alpha")
        self.assertIn(t, out)
        self.assertIn("token: ", out)
        self.assertEqual(self.status(t), "running")
        self.assertIn("no free task", self.refused("next", "--as", "alpha"))

    def test_release_hands_the_task_back(self):
        t = board.add(self.conn, "hand back")
        self.cli("claim", t, "--as", "alpha")
        self.cli("release", t, "--as", "alpha", "--reason", "need a human")
        self.assertEqual(self.status(t), "ready")
        self.assertIn("does not hold", self.refused("release", t, "--as", "beta"))

    def test_reopen_puts_a_cancelled_task_back(self):
        t = board.add(self.conn, "changed my mind")
        self.cli("cancel", t)
        self.cli("reopen", t)
        self.assertEqual(self.status(t), "ready")
        self.assertIn("not blocked, done or cancelled", self.refused("reopen", t))

    def test_down_and_up_change_an_agent_by_hand(self):
        path = Path(self.tmp.name) / "agents.json"
        path.write_text('{"alpha": {"cmd": ["x"]}}')
        with mock.patch.dict(os.environ, {"MINION_AGENTS_AGENTS": str(path)}):
            self.cli("down", "alpha", "--minutes", "30", "--reason", "resting")
            self.assertFalse(routing.is_up(self.conn, "alpha"))
            self.cli("up", "alpha")
            self.assertTrue(routing.is_up(self.conn, "alpha"))

    def test_show_json_has_the_events(self):
        t = board.add(self.conn, "shown")
        board.note(self.conn, t, "alpha", "a checkpoint")
        row = json.loads(self.cli("show", t, "--json"))
        self.assertEqual(row["id"], t)
        self.assertEqual([e["kind"] for e in row["events"]], ["created", "note"])
        self.assertIn("no task", self.refused("show", "t_nope"))



class Terminal(io.StringIO):
    """Standard input that says it is a terminal, with the answers a person would type."""

    def isatty(self):
        return True


class DeleteCliTest(Base):
    """minion-agents delete: which tasks, the question before it acts, and what it refuses."""

    def cli(self, *args, stdin=None):
        env = mock.patch.dict(os.environ, {"MINION_AGENTS_DB": self.db_path})
        with env, contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err, \
                mock.patch("sys.stdin", stdin or io.StringIO()):
            cli.main(list(args))
        return out.getvalue() + err.getvalue()

    def refused(self, *args, stdin=None):
        with self.assertRaises(SystemExit) as stop:
            self.cli(*args, stdin=stdin)
        return str(stop.exception)

    def count(self):
        return self.conn.execute("SELECT count(*) FROM tasks").fetchone()[0]

    def finish(self, title):
        t = board.add(self.conn, title)
        board.claim(self.conn, t, "alpha"); board.done(self.conn, t, "alpha", "ok")
        return t

    def test_named_tasks_with_yes(self):
        a, b, c = board.add(self.conn, "a"), board.add(self.conn, "b"), board.add(self.conn, "c")
        out = self.cli("delete", a, b, "--yes")
        self.assertIn("deleted 2 tasks", out)
        self.assertEqual([r["id"] for r in self.conn.execute("SELECT id FROM tasks")], [c])

    def test_finished_takes_done_and_cancelled_only(self):
        self.finish("done")
        open_ = board.add(self.conn, "open")
        cancelled = board.add(self.conn, "cancelled")
        board.cancel(self.conn, cancelled)
        self.cli("delete", "--finished", "--yes")
        self.assertEqual([r["id"] for r in self.conn.execute("SELECT id FROM tasks")], [open_])
        self.assertIn("nothing to delete", self.cli("delete", "--finished", "--yes"))  # none left is no error

    def test_all_keeps_a_running_task_and_says_why(self):
        board.add(self.conn, "ready")
        running = board.add(self.conn, "running")
        board.claim(self.conn, running, "alpha", ttl=600)
        out = self.cli("delete", "--all", "--yes")
        self.assertIn(f"kept {running}: running (alpha)", out)
        self.assertIn("deleted 1 task", out)
        self.assertEqual(self.count(), 1)

    def test_before_limits_to_older_tasks(self):
        old, new = self.finish("old"), self.finish("new")
        self.conn.execute("UPDATE tasks SET updated_at = ? WHERE id = ?",
                          (time.mktime(time.strptime("2026-01-05", "%Y-%m-%d")), old))
        self.cli("delete", "--finished", "--before", "2026-02-01", "--yes")
        self.assertIsNone(db.get(self.conn, old))
        self.assertIsNotNone(db.get(self.conn, new))

    def test_dry_run_changes_nothing(self):
        t = board.add(self.conn, "listed only")
        out = self.cli("delete", t, "--dry-run")
        self.assertIn("listed only", out)
        self.assertIn("would delete 1 task", out)
        self.assertEqual(self.count(), 1)

    def test_asks_first_and_only_yes_deletes(self):
        t = board.add(self.conn, "asked")
        self.assertIn("nothing deleted", self.refused("delete", t, stdin=Terminal("n\n")))
        self.assertEqual(self.count(), 1)
        out = self.cli("delete", t, stdin=Terminal("y\n"))
        self.assertIn("for good", out)
        self.assertEqual(self.count(), 0)

    def test_closed_input_is_a_no(self):
        t = board.add(self.conn, "x")
        self.assertIn("nothing deleted", self.refused("delete", t, stdin=Terminal("")))
        self.assertEqual(self.count(), 1)

    def test_tasks_taken_while_asked_are_kept_and_refused(self):
        t = board.add(self.conn, "taken while asked")
        conn = self.conn

        class Claims(Terminal):
            def readline(self, *args):
                board.claim(conn, t, "alpha", ttl=600)  # an agent takes it before the person answers
                return "y\n"

        message = self.refused("delete", t, stdin=Claims())
        self.assertIn("every task was claimed or removed in the meantime", message)
        self.assertEqual(self.status(t), "running")

    def test_known_and_unknown_ids_together_delete_the_known_ones(self):
        t = board.add(self.conn, "known")
        out = self.cli("delete", t, "t_nope", "--yes")
        self.assertIn("kept t_nope: no such task", out)
        self.assertIn("deleted 1 task", out)
        self.assertEqual(self.count(), 0)

    def test_dry_run_with_finished_lists_and_keeps(self):
        done = self.finish("done")
        running = board.add(self.conn, "running")
        board.claim(self.conn, running, "alpha", ttl=600)
        out = self.cli("delete", "--all", "--dry-run")
        self.assertIn(done, out)
        self.assertIn(f"kept {running}: running (alpha)", out)
        self.assertIn("would delete 1 task", out)
        self.assertEqual(self.count(), 2)

    def test_some_tasks_taken_while_asked_are_kept_and_the_rest_go(self):
        taken, free = board.add(self.conn, "taken"), board.add(self.conn, "free")
        conn = self.conn

        class Claims(Terminal):
            def readline(self, *args):
                board.claim(conn, taken, "alpha", ttl=600)
                return "y\n"

        out = self.cli("delete", taken, free, stdin=Claims())
        self.assertIn(f"kept {taken}: running (alpha)", out)
        self.assertIn("deleted 1 task", out)
        self.assertIsNone(db.get(self.conn, free))
        self.assertEqual(self.status(taken), "running")

    def test_before_works_with_all_too(self):
        old, new = board.add(self.conn, "old"), board.add(self.conn, "new")
        self.conn.execute("UPDATE tasks SET updated_at = ? WHERE id = ?",
                          (time.mktime(time.strptime("2026-01-05", "%Y-%m-%d")), old))
        self.cli("delete", "--all", "--before", "2026-02-01", "--yes")
        self.assertIsNone(db.get(self.conn, old))
        self.assertIsNotNone(db.get(self.conn, new))

    def test_next_on_a_task_deleted_right_after_the_claim_is_refused(self):
        t = board.add(self.conn, "claimed then deleted")
        real = cli.claim_next

        def claim_then_delete(conn, agent, ttl, could):
            got = real(conn, agent, 0.01)
            time.sleep(0.05)  # expired on any clock (Windows ticks in ~15 ms), so delete may take it
            board.delete(conn, [t])
            return got

        with mock.patch.object(cli, "claim_next", claim_then_delete):
            self.assertIn("was deleted right after you claimed it", self.refused("next", "--as", "alpha"))

    def test_add_follow_is_refused_when_the_earlier_task_vanishes_meanwhile(self):
        earlier = board.add(self.conn, "earlier")
        real = cli.check_new_task

        def check_then_delete(conn, *args):
            folder = real(conn, *args)
            board.delete(conn, [earlier])  # deleted in another terminal between the check and the insert
            return folder

        with mock.patch.object(cli, "check_new_task", check_then_delete):
            self.assertIn(f"no task {earlier}", self.refused("add", "follow-up", "--follow", earlier))
        self.assertEqual(self.count(), 0)

    def test_refuses_without_a_terminal_or_yes(self):
        t = board.add(self.conn, "x")
        self.assertIn("add --yes", self.refused("delete", t))
        self.assertEqual(self.count(), 1)

    def test_bad_combinations_are_refused(self):
        t = board.add(self.conn, "x")
        with contextlib.redirect_stderr(io.StringIO()) as err:
            for args in ([], [t, "--all"], ["--before", "2026-01-01"], ["--finished", "--before", "soon"]):
                with self.subTest(args), self.assertRaises(SystemExit):
                    cli.main(["delete", *args])
        self.assertIn("give task IDs, or --finished or --all", err.getvalue())
        self.assertIn("--before goes with --finished or --all", err.getvalue())
        self.assertIn("is not a date", err.getvalue())

    def test_an_unknown_id_is_named_and_refused(self):
        with self.assertRaises(SystemExit) as stop, contextlib.redirect_stderr(io.StringIO()) as err, \
                contextlib.redirect_stdout(io.StringIO()), mock.patch.dict(os.environ, {"MINION_AGENTS_DB": self.db_path}):
            cli.main(["delete", "t_nope", "--yes"])
        self.assertEqual(stop.exception.code, 1)
        self.assertIn("kept t_nope: no such task", err.getvalue())

    def test_a_dispatched_run_may_not_delete(self):
        t = board.add(self.conn, "x")
        with mock.patch.dict(os.environ, {dispatcher.RUN_VAR: t}):
            self.assertIn("a person's call", self.refused("delete", t, "--yes"))
        self.assertEqual(self.count(), 1)


class AfterCliTest(Base):
    """add --after, and how list and show say a task is waiting."""
    cli = FanOutTest.cli
    refused = FanOutTest.refused

    def test_add_after_waits_and_list_and_show_say_on_what(self):
        first = self.cli("add", "first").strip()
        late = self.cli("add", "late", "--after", first).strip()
        self.assertEqual(board.waiting_on(self.conn, late), [(first, "ready")])
        listed = [line for line in self.cli("list").splitlines() if line.startswith(late)][0]
        self.assertIn("waiting", listed)
        self.assertIn(f"on {first}", listed)
        self.assertIn(f"waiting:  on {first}", self.cli("show", late))
        self.assertEqual(json.loads(self.cli("show", late, "--json"))["status"], "waiting")

    def test_a_cancelled_dependency_is_shown_plainly(self):
        first = self.cli("add", "first").strip()
        late = self.cli("add", "late", "--after", first).strip()
        self.cli("cancel", first)
        self.assertIn(f"{first} (cancelled)", self.cli("show", late))
        self.assertIn(f"{first} (cancelled)", [line for line in self.cli("list").splitlines() if line.startswith(late)][0])

    def test_add_after_is_refused_for_a_missing_or_cancelled_task(self):
        self.assertIn("no task t_nope", self.refused("add", "x", "--after", "t_nope"))
        first = self.cli("add", "first").strip()
        self.cli("cancel", first)
        self.assertIn("cancelled", self.refused("add", "x", "--after", first))

    def test_after_works_with_follow_hold_and_fan_out(self):
        first = self.cli("add", "first", "--to", "alpha").strip()
        other = self.cli("add", "other").strip()
        late = self.cli("add", "late", "--follow", first, "--after", other, "--after", first, "--hold").strip()
        self.assertEqual({d for d, _ in board.waiting_on(self.conn, late)}, {first, other})
        self.assertEqual((db.get(self.conn, late)["follows"], db.get(self.conn, late)["held"]), (first, 1))
        ids = self.cli("add", "both", "--to", "alpha", "--to", "beta", "--after", other).split()
        self.assertEqual([board.waiting_on(self.conn, t) for t in ids], [[(other, "ready")]] * 2)

    def test_delete_keeps_a_task_that_is_waited_on_unless_both_are_named(self):
        first = self.cli("add", "first").strip()
        late = self.cli("add", "late", "--after", first).strip()
        self.assertIn(f"kept {first}: {late} waits on it", self.refused("delete", first, "--yes"))
        self.assertIsNotNone(db.get(self.conn, first))
        self.cli("delete", first, late, "--yes")
        self.assertIsNone(db.get(self.conn, first))


class UntilCliTest(Base):
    """add --until, ok, and the rule that a run may not use it."""
    cli = FanOutTest.cli
    refused = FanOutTest.refused

    def test_add_until_stores_the_checks_and_list_and_show_say_so(self):
        t = self.cli("add", "build", "--until", "glab mr view 4434", "--until", "second check").strip()
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM task_checks WHERE task_id = ?", (t,)).fetchone()[0], 2)
        listed = [line for line in self.cli("list").splitlines() if line.startswith(t)][0]
        self.assertIn("waiting", listed)
        self.assertIn("2 checks", listed)
        self.assertIn("until:    glab mr view 4434 (not run yet)", self.cli("show", t))

    def test_until_is_refused_inside_a_run(self):
        t = board.add(self.conn, "own")
        with mock.patch.dict(os.environ, {dispatcher.RUN_VAR: t}):
            self.assertIn("person", self.refused("add", "x", "--until", "echo hi"))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 1)

    def test_ok_releases_the_checks_and_the_task_can_run(self):
        t = self.cli("add", "build", "--until", "false").strip()
        self.assertIn("approved", self.cli("ok", t))
        self.assertTrue(board.claim(self.conn, t, "alpha"))
        self.assertIn("not held", self.refused("ok", t))

    def test_ok_on_a_held_task_says_it_still_waits_on_its_checks(self):
        t = self.cli("add", "deploy", "--hold", "--until", "false").strip()
        self.assertIn("still waiting on 1 check", self.cli("ok", t))
        self.assertIn("the next dispatch may run it", self.cli("ok", t))

    def test_show_json_has_the_checks(self):
        t = self.cli("add", "build", "--until", "glab mr view 4434").strip()
        checks = json.loads(self.cli("show", t, "--json"))["checks"]
        self.assertEqual([(c["cmd"], c["passed_at"], c["last_exit"]) for c in checks], [("glab mr view 4434", None, None)])

    def test_only_a_loop_spaces_its_checks_out(self):
        gaps = []
        with mock.patch.object(cli, "dispatch", side_effect=lambda conn, **kw: gaps.append(kw["check_every"])), \
                mock.patch.object(cli.time, "sleep", side_effect=KeyboardInterrupt):
            self.cli("dispatch")  # a person asking now gets an answer now
            with self.assertRaises(KeyboardInterrupt):
                self.cli("dispatch", "--loop", "5")
        self.assertEqual(gaps, [0, dispatcher.CHECK_EVERY])

    def test_until_with_after_and_hold_needs_everything(self):
        first = self.cli("add", "first").strip()
        t = self.cli("add", "x", "--until", "true", "--after", first, "--hold").strip()
        self.assertEqual(view.shown_status(db.get(self.conn, t)), "held")
        self.assertIn(f"on {first}, 1 check", self.cli("show", t))


if __name__ == "__main__":
    unittest.main()
