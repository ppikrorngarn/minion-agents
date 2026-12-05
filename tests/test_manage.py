"""minion-agents agent add, remove and edit."""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from minion_agents import board, cli, db, manage, routing

PY = sys.executable


class Home(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.dict(os.environ, {"MINION_AGENTS_HOME": self.tmp.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("MINION_AGENTS_RUN", None)
        self.path = Path(self.tmp.name) / "agents.json"

    def file(self):
        return json.loads(self.path.read_text())

    def run_cli(self, *argv):
        """(exit code or message, stdout, stderr) of one command."""
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                cli.main(list(argv))
            except SystemExit as stop:
                code = stop.code or 0
        return code, out.getvalue(), err.getvalue()


class AddTest(Home):
    def test_first_agent_makes_the_file(self):
        manage.add_agent("bot", cmd="bot run --read-only")
        self.assertEqual(self.file(), {"bot": {"cmd": ["bot", "run", "--read-only", "{prompt}"], "reply": "stdout"}})

    @unittest.skipIf(sys.platform == "win32", "POSIX file modes")
    def test_the_file_stays_private(self):
        manage.add_agent("bot", cmd="bot run")
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_the_others_and_their_order_are_kept(self):
        self.path.write_text(json.dumps({"$roots": ["~/code"], "one": {"cmd": ["one", "{prompt}"], "parallel": 2}}))
        manage.add_agent("two", cmd="two run", cmd_edit="two run --write")
        raw = self.file()
        self.assertEqual(list(raw), ["$roots", "one", "two"])
        self.assertEqual(raw["one"], {"cmd": ["one", "{prompt}"], "parallel": 2})
        self.assertEqual(raw["two"]["cmd_edit"], ["two", "run", "--write", "{prompt}"])

    def test_a_command_with_its_own_prompt_word_gets_no_second_one(self):
        manage.add_agent("bot", cmd="bot --ask {prompt} --quiet")
        self.assertEqual(self.file()["bot"]["cmd"], ["bot", "--ask", "{prompt}", "--quiet"])

    def test_a_command_needs_a_name(self):
        with self.assertRaises(ValueError) as raised:
            manage.add_agent(None, cmd="bot run")
        self.assertIn("give the agent a name", str(raised.exception))

    def test_the_command_line_replaces_in_place_with_force(self):
        self.path.write_text(json.dumps({"one": {"cmd": ["one", "{prompt}"]}, "two": {"cmd": ["two", "{prompt}"]}}))
        code, _, _ = self.run_cli("agent", "add", "one", "--cmd", "other", "--cmd-edit", "other -w")
        self.assertIn("already in agents.json", code)
        code, out, _ = self.run_cli("agent", "add", "one", "--cmd", "other", "--cmd-edit", "other -w", "--force")
        self.assertEqual(code, 0)
        self.assertIn("replaced one", out)
        self.assertEqual(list(self.file()), ["one", "two"])
        self.assertEqual(self.file()["one"]["cmd_edit"], ["other", "-w", "{prompt}"])

    def test_a_file_that_cannot_be_written_is_a_refusal_not_a_crash(self):
        with mock.patch.object(manage.paths, "private_file", side_effect=PermissionError("read-only disk")):
            code, _, _ = self.run_cli("agent", "add", "bot", "--cmd", "bot run")
        self.assertIn("refused: read-only disk", code)

    def test_a_write_that_fails_leaves_the_old_file_whole(self):
        self.path.write_text(json.dumps({"one": {"cmd": ["one", "{prompt}"]}}))
        text = self.path.read_text()
        with mock.patch.object(manage.os, "replace", side_effect=OSError("disk full")):
            code, _, _ = self.run_cli("agent", "add", "bot", "--cmd", "bot run")
        self.assertIn("refused: disk full", code)
        self.assertEqual(self.path.read_text(), text)
        self.assertEqual([p.name for p in Path(self.tmp.name).iterdir()], ["agents.json"])

    def test_hooks_and_roots_survive_an_add_and_a_remove(self):
        settings = {"$hooks": {"done": ["say", "{title}"]}, "$roots": ["~/code"], "$lists": {"l": ["-x"]}}
        self.path.write_text(json.dumps({**settings, "one": {"cmd": ["one", "@l", "{prompt}"]}}))
        manage.add_agent("two", cmd="two run")
        manage.remove_agent("two")
        self.assertEqual(self.file(), {**settings, "one": {"cmd": ["one", "@l", "{prompt}"]}})

    def test_stdin_adds_no_prompt_word(self):
        manage.add_agent("bot", cmd="bot run", stdin=True)
        self.assertEqual(self.file()["bot"]["cmd"], ["bot", "run"])
        with self.assertRaises(ValueError):
            manage.add_agent("other", cmd="bot run {prompt}", stdin=True)

    def test_a_utf8_file_keeps_its_names_whatever_the_machines_encoding(self):
        raw = {"caf\u00e9": {"cmd": ["bot", "--name=\u00e9", "{prompt}"]}}
        self.path.write_bytes(json.dumps(raw, ensure_ascii=False).encode("utf-8"))
        manage.add_agent("two", cmd="two run")
        manage.remove_agent("two")
        self.assertEqual(json.loads(self.path.read_bytes().decode("utf-8")), raw)
        self.assertTrue(self.path.read_bytes().isascii())  # so every other reader gets it right as well

    def test_an_existing_name_needs_force_and_keeps_its_place(self):
        self.path.write_text(json.dumps({"one": {"cmd": ["one", "{prompt}"]}, "two": {"cmd": ["two", "{prompt}"]}}))
        with self.assertRaises(ValueError):
            manage.add_agent("one", cmd="other")
        manage.add_agent("one", cmd="other", force=True)
        self.assertEqual(list(self.file()), ["one", "two"])
        self.assertEqual(self.file()["one"]["cmd"], ["other", "{prompt}"])

    def test_refusals_leave_the_file_alone(self):
        self.path.write_text(json.dumps({"one": {"cmd": ["one", "{prompt}"]}}))
        text = self.path.read_text()
        for kwargs in ({"name": "$lists", "cmd": "x"}, {"name": "x"}, {"name": "x", "cmd": "x {promt}"},
                       {"name": "x", "cmd": " "}):
            with self.subTest(kwargs), self.assertRaises(ValueError):
                manage.add_agent(**kwargs)
        self.assertEqual(self.path.read_text(), text)

    def test_a_file_that_is_not_json_is_refused(self):
        self.path.write_text("{not json")
        with self.assertRaises(ValueError):
            manage.add_agent("x", cmd="x")
        self.assertEqual(self.path.read_text(), "{not json")

    def test_a_problem_the_file_already_had_does_not_block_an_add(self):
        self.path.write_text(json.dumps({"old": {"cmd": ["old", "{promt}"]}}))
        manage.add_agent("new", cmd="new run")
        self.assertIn("new", self.file())


class RemoveTest(Home):
    def setUp(self):
        super().setUp()
        self.path.write_text(json.dumps({"one": {"cmd": [PY, "{prompt}"]}, "two": {"cmd": [PY, "{prompt}"]}}))

    def test_removes_just_that_agent(self):
        manage.remove_agent("one")
        self.assertEqual(list(self.file()), ["two"])

    def test_refuses_an_unknown_name_a_setting_and_the_last_agent(self):
        for name in ("three", "$lists"):
            with self.subTest(name), self.assertRaises(ValueError):
                manage.remove_agent(name)
        manage.remove_agent("one")
        with self.assertRaises(ValueError) as raised:
            manage.remove_agent("two")
        self.assertIn("only agent", str(raised.exception))
        self.assertEqual(list(self.file()), ["two"])

    def test_the_command_line_names_open_tasks_and_clears_the_rest_row(self):
        conn = db.connect()
        self.addCleanup(conn.close)
        waiting = board.add(conn, "still to do", "", "one")
        finished = board.add(conn, "finished", "", "one")
        board.claim(conn, finished, "one", 900)
        board.done(conn, finished, "one", "ok")
        routing.set_down(conn, "one", 60, "resting")
        conn.commit()
        code, out, err = self.run_cli("agent", "remove", "one")
        self.assertEqual(code, 0)
        self.assertIn("removed one", out)
        self.assertIn(waiting, err)
        self.assertNotIn(finished, err)
        self.assertIsNone(routing.agent_row(conn, "one"))

    def test_no_board_is_made_just_to_remove_an_agent(self):
        code, _, _ = self.run_cli("agent", "remove", "one")
        self.assertEqual(code, 0)
        self.assertFalse((Path(self.tmp.name) / "board.db").exists())

    def test_the_command_line_refuses_with_a_message(self):
        code, _, _ = self.run_cli("agent", "remove", "three")
        self.assertIn("refused: three is not an agent", code)


class EditTest(Home):
    def test_opens_the_editor_then_runs_doctor(self):
        self.path.write_text(json.dumps({"one": {"cmd": [PY, "{prompt}"]}}))
        broken = "import sys, json; json.dump({'one': {'cmd': 'not a list'}}, open(sys.argv[1], 'w'))"
        with mock.patch.dict(os.environ, {"EDITOR": f'"{PY}" -c "{broken}"'}):
            os.environ.pop("VISUAL", None)
            code, out, _ = self.run_cli("agent", "edit")
        self.assertEqual(code, 1)
        self.assertIn('one: needs a "cmd" list', out)

    def test_a_good_file_after_the_editor_is_all_good(self):
        self.path.write_text(json.dumps({"one": {"cmd": [PY, "{prompt}"]}}))
        with mock.patch.dict(os.environ, {"EDITOR": f'"{PY}" -c pass'}):
            os.environ.pop("VISUAL", None)
            code, out, _ = self.run_cli("agent", "edit")
        self.assertEqual(code, 0)
        self.assertIn("all good", out)

    def test_the_editor_is_split_the_way_commands_are(self):
        """split_command keeps a Windows path's backslashes (tested with init); the editor must go through it."""
        self.path.write_text(json.dumps({"one": {"cmd": [PY, "{prompt}"]}}))
        with mock.patch.dict(os.environ, {"EDITOR": "my editor"}), \
                mock.patch.object(manage, "split_command", return_value=["ed", "-n"]) as split, \
                mock.patch.object(manage.subprocess, "call") as call:
            os.environ.pop("VISUAL", None)
            manage.edit_agents()
        split.assert_called_once_with("my editor")
        self.assertEqual(call.call_args[0][0], ["ed", "-n", str(self.path)])

    def test_refuses_without_an_editor_or_a_file(self):
        with mock.patch.dict(os.environ, {"EDITOR": "true"}):
            with self.assertRaises(ValueError):
                manage.edit_agents()  # no file yet
        self.path.write_text(json.dumps({"one": {"cmd": [PY, "{prompt}"]}}))
        with mock.patch.dict(os.environ):
            os.environ.pop("EDITOR", None)
            os.environ.pop("VISUAL", None)
            with self.assertRaises(ValueError) as raised:
                manage.edit_agents()
        self.assertIn(str(self.path), str(raised.exception))


class GuardTest(Home):
    def test_an_agent_inside_a_run_may_not_change_the_agents(self):
        with mock.patch.dict(os.environ, {"MINION_AGENTS_RUN": "t_1"}):
            code, _, _ = self.run_cli("agent", "add", "x", "--cmd", "x")
        self.assertIn("a person's call", code)
        self.assertFalse(self.path.exists())

    def test_remove_and_edit_are_refused_inside_a_run_too(self):
        self.path.write_text(json.dumps({"one": {"cmd": [PY, "{prompt}"]}, "two": {"cmd": [PY, "{prompt}"]}}))
        text = self.path.read_text()
        with mock.patch.dict(os.environ, {"MINION_AGENTS_RUN": "t_1", "EDITOR": "true"}):
            for argv in (["agent", "remove", "one"], ["agent", "edit"]):
                code, _, _ = self.run_cli(*argv)
                self.assertIn("a person's call", code, argv)
        self.assertEqual(self.path.read_text(), text)
