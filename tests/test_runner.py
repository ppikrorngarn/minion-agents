"""Running one agent: traces, commits, sessions and stopping agents."""
import contextlib
import io
import json
import locale
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from minion_agents import board, cli, config, db, dispatcher, limits, routing, runner, view
from tests.support import BROKEN, ECHO, OK, PY, Base


# An agent that adds a.txt, changes b.txt, deletes c.txt and also edits notes.txt,
# which already had changes before the task.
EDITOR = {"cmd_edit": [PY, "-c", (
    "from pathlib import Path\n"
    "Path('a.txt').write_text('new\\n'); Path('b.txt').write_text('changed\\n'); Path('c.txt').unlink()\n"
    "Path('notes.txt').write_text(Path('notes.txt').read_text() + 'agent line\\n')\n"
    "print('Done the edits.\\nCOMMIT: Add a, change b, drop c')")],
    "cmd": [PY, "-c", "print('read only')"]}


class TraceTest(Base):
    """Every run leaves a `run` event and a trace file with what the agent printed."""

    def runs_dir(self):
        return Path(self.db_path).parent / "runs"

    def run_event(self, t):
        return [e["text"] for e in self.conn.execute("SELECT text FROM events WHERE task_id = ? AND kind = 'run'", (t,))]

    def test_run_event_and_trace_for_a_good_run(self):
        noisy = {"cmd": [PY, "-c", "import sys; sys.stderr.write('warming up\\n'); print('the reply')"]}
        t = board.add(self.conn, "traced", to="alpha")
        self.dispatch({"alpha": noisy})
        (line,) = self.run_event(t)
        self.assertRegex(line, r"^\d+s exit=0 log=.*[/\\]runs[/\\]" + t + r"[/\\]1-alpha\.log$")
        trace = Path(line.split("log=", 1)[1])
        text = trace.read_text()
        self.assertIn("command: " + PY, text)
        self.assertIn("outcome: done", text)
        self.assertIn("--- stdout ---\nthe reply", text)
        self.assertIn("--- stderr ---\nwarming up", text)
        self.assertEqual(db.get(self.conn, t)["result"], "the reply")  # the reply itself is unchanged

    @unittest.skipIf(sys.platform == "win32", "POSIX file modes")
    def test_traces_are_private(self):
        t = board.add(self.conn, "traced", to="alpha")
        self.dispatch({"alpha": OK})
        self.assertEqual(self.runs_dir().stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.runs_dir() / t).stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.runs_dir() / t / "1-alpha.log").stat().st_mode & 0o777, 0o600)

    def test_a_command_without_prompt_gets_it_on_stdin(self):
        reader = {"cmd": [PY, "-c", "import sys; print('got: ' + sys.stdin.read().splitlines()[0])"]}
        t = board.add(self.conn, "by stdin", to="alpha")
        self.dispatch({"alpha": reader})
        self.assertEqual(db.get(self.conn, t)["result"], f"got: You are alpha, taking task {t} from the shared agent board.")
        text = (self.runs_dir() / t / "1-alpha.log").read_text()
        self.assertIn("--- stdin ---\nYou are alpha", text)  # the trace still has the whole prompt
        self.assertNotIn(t, text.split("\n", 1)[0])             # and the command line does not
        t2 = board.add(self.conn, "by argument", to="beta")
        self.dispatch({"beta": ECHO})
        self.assertNotIn("--- stdin ---", (self.runs_dir() / t2 / "1-beta.log").read_text())

    def test_every_attempt_gets_its_own_trace(self):
        t = board.add(self.conn, "retried")
        self.dispatch({"alpha": BROKEN, "beta": OK})
        lines = self.run_event(t)
        self.assertEqual(len(lines), 2)
        self.assertIn("exit=1", lines[0]); self.assertIn(os.sep + "1-alpha.log", lines[0])
        self.assertIn("exit=0", lines[1]); self.assertIn(os.sep + "2-beta.log", lines[1])
        self.assertIn("outcome: failed", (self.runs_dir() / t / "1-alpha.log").read_text())

    def test_timeout_is_traced_too(self):
        slow = {"cmd": [PY, "-c", "import time; print('partial', flush=True); time.sleep(5)"]}
        t = board.add(self.conn, "slow", to="alpha", strict=True)
        dispatcher.dispatch(self.conn, agents={"alpha": slow}, timeout=1, say=lambda l: None)
        line = self.run_event(t)[0]
        self.assertIn("exit=-", line)
        trace = (self.runs_dir() / t / "1-alpha.log").read_text()
        self.assertIn("outcome: timed out after 1s", trace)
        self.assertIn("--- stdout ---\npartial", trace)  # what it printed before time ran out is kept

    def test_json_that_is_not_an_object_is_a_failed_run_with_its_trace(self):
        # A program may print a list of messages, or an error as a bare string, where an object with the key was expected.
        listing = {"cmd": [PY, "-c", "print('[\"You have hit your usage limit\"]')"], "reply": "json:result"}
        t = board.add(self.conn, "list", to="alpha", strict=True)
        self.dispatch({"alpha": listing, "beta": OK})
        (line,) = self.run_event(t)
        self.assertIn("exit=0", line)
        self.assertIn("outcome: empty reply", (self.runs_dir() / t / "1-alpha.log").read_text())
        self.assertIn(("alpha", "limited"), self.kinds(t))  # the limit check still reads what the program printed

    def test_a_null_reply_is_an_empty_reply(self):
        agent = {"cmd": [PY, "-c", "import json; print(json.dumps(dict(result=None)))"], "reply": "json:result"}
        t = board.add(self.conn, "null", to="alpha", strict=True)
        self.dispatch({"alpha": agent})
        self.assertIn("outcome: empty reply", (self.runs_dir() / t / "1-alpha.log").read_text())
        self.assertNotIn(("alpha", "done"), self.kinds(t))

    def test_json_nested_too_deep_is_a_failed_run_with_its_trace(self):
        agent = {"cmd": [PY, "-c", "print('[' * 200000)"], "reply": "json:result"}
        t = board.add(self.conn, "deep", to="alpha", strict=True)
        self.dispatch({"alpha": agent})
        self.assertIn("exit=0", self.run_event(t)[0])
        self.assertIn("outcome: empty reply", (self.runs_dir() / t / "1-alpha.log").read_text())

    def test_usage_figures_from_the_output(self):
        agent = {"cmd": [PY, "-c", "import json; print(json.dumps(dict(result='hi', total_cost_usd=0.0312, num_turns=7)))"],
                 "reply": "json:result",
                 "usage": {"cost": r'"total_cost_usd":\s*([0-9.]+)', "turns": r'"num_turns":\s*(\d+)'}}
        t = board.add(self.conn, "costly", to="alpha")
        self.dispatch({"alpha": agent})
        self.assertIn(" exit=0 cost=0.0312 turns=7 log=", self.run_event(t)[0])
        self.assertEqual(runner.usage_line({"cost": r"nothing-(\d+)"}, "no match here"), "")

    def test_show_prints_the_run_event(self):
        t = board.add(self.conn, "shown", to="alpha")
        self.dispatch({"alpha": OK})
        with mock.patch.dict(os.environ, {"MINION_AGENTS_DB": self.db_path}), contextlib.redirect_stdout(io.StringIO()) as out:
            cli.main(["show", t])
        self.assertRegex(out.getvalue(), r"alpha\s+run\s+\d+s exit=0 log=")


class StopTest(Base):
    """stop_all and the stopping flag: stopping the dispatcher stops every agent, and no new one starts."""

    def setUp(self):
        super().setUp()
        runner.reset_stop()
        self.addCleanup(runner.reset_stop)

    def test_stop_all_keeps_going_when_one_process_cannot_be_killed(self):
        bad, good = mock.Mock(), mock.Mock()
        with runner._live_lock:
            runner._live.update((bad, good))

        def discard():
            with runner._live_lock:
                runner._live.difference_update((bad, good))
        self.addCleanup(discard)

        tried = []

        def stop(proc):
            tried.append(proc)
            if proc is bad:
                raise PermissionError(13, "Access is denied")  # EPERM on Windows
        with mock.patch.object(runner, "stop_group", side_effect=stop):
            runner.stop_all()  # must not raise, and must still try the other process
        self.assertEqual(set(tried), {bad, good})

    def test_an_interrupted_wait_stops_the_process(self):
        """Ctrl+C reaches the dispatcher only: the child is in its own group, so the wait must stop it."""
        started = []

        def interrupted(proc, *args, **kw):
            started.append(proc)
            raise KeyboardInterrupt
        with mock.patch.object(runner.subprocess.Popen, "wait", interrupted):
            with self.assertRaises(KeyboardInterrupt):
                runner.start_and_wait([PY, "-c", "import time; time.sleep(60)"], None, 60, None, None)
        self.assertIsNotNone(started[0].wait(timeout=10))

    def test_output_that_is_not_text_does_not_raise(self):
        code = "import sys; sys.stdout.buffer.write(bytes([0xff, 0xfe, 0x81]) + b' still here'); sys.exit(3)"
        proc = runner.start_and_wait([PY, "-c", code], None, 30, None, None)
        self.assertEqual(proc.returncode, 3)
        self.assertIn("still here", proc.stdout)

    def test_stop_group_swallows_oserror_from_kill(self):
        for name in ("posix", "nt"):
            proc = mock.Mock()
            proc.pid = 4321
            proc.kill.side_effect = PermissionError("denied")
            with mock.patch.object(runner.os, "name", name), \
                    mock.patch.object(runner.os, "kill", side_effect=OSError("gone"), create=True), \
                    mock.patch.object(runner.os, "killpg", side_effect=OSError("gone"), create=True), \
                    mock.patch.object(runner.signal, "CTRL_BREAK_EVENT", 1, create=True), \
                    mock.patch.object(runner.signal, "SIGKILL", 9, create=True):  # absent on Windows
                runner.stop_group(proc)  # must not raise on either platform
            proc.kill.assert_called()

    def test_agent_submitted_after_stop_all_does_not_run(self):
        mark = Path(self.tmp.name) / "ran"
        runner.stop_all()
        with self.assertRaises(OSError):
            runner.start_and_wait([PY, "-c", "import sys; open(sys.argv[1], 'w').close()", str(mark)],
                                  self.tmp.name, 30, None, None)
        self.assertFalse(mark.exists())  # it never started

    def test_agent_started_while_stop_all_runs_is_killed_at_once(self):
        # stop_all lands after Popen but before the process is registered: it must still be killed,
        # not left to run to its full timeout.
        real_popen = subprocess.Popen
        started = []

        def popen_then_stop(*args, **kwargs):
            proc = real_popen(*args, **kwargs)
            started.append(proc)
            runner.stop_all()
            return proc
        with mock.patch.object(runner.subprocess, "Popen", side_effect=popen_then_stop):
            with self.assertRaises(OSError):
                runner.start_and_wait([PY, "-c", "import time; time.sleep(30)"], self.tmp.name, 30, None, None)
        self.assertIsNotNone(started[0].poll())  # killed and reaped, not still running

    LEAVES_A_CHILD = ("import subprocess, sys\n"
                      "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(8)'])\n"
                      "print('the whole reply', flush=True)\n"
                      "if sys.argv[1:]: import time; time.sleep(60)")

    def test_a_child_that_keeps_the_output_open_does_not_hold_up_the_run(self):
        with mock.patch.object(runner, "LINGER", 0.5):
            proc = runner.start_and_wait([PY, "-c", self.LEAVES_A_CHILD], self.tmp.name, 6, None, None)
        self.assertEqual((proc.returncode, proc.stdout.strip()), (0, "the whole reply"))

    @unittest.skipIf(os.name == "nt", "Windows stops the group another way")
    def test_what_is_left_running_is_stopped(self):
        """It would go on in the task's folder, and each one holds two open files of the dispatcher."""
        beats = Path(self.tmp.name) / "beats"
        child = f"import time\nwhile True: open({str(beats)!r}, 'a').write('x'); time.sleep(0.05)"
        code = f"import subprocess, sys; subprocess.Popen([sys.executable, '-c', {child!r}]); print('reply')"
        before = threading.active_count()
        with mock.patch.object(runner, "LINGER", 1):
            runner.start_and_wait([PY, "-c", code], self.tmp.name, 30, None, None)
        size = beats.stat().st_size
        time.sleep(0.5)
        self.assertEqual(beats.stat().st_size, size)
        self.assertEqual(threading.active_count(), before)

    @unittest.skipIf(os.name == "nt", "Windows stops the group another way")
    def test_stop_run_stops_what_the_agent_started_too(self):
        beats = Path(self.tmp.name) / "beats"
        child = f"import time\nwhile True: open({str(beats)!r}, 'a').write('x'); time.sleep(0.05)"
        code = f"import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', {child!r}]); time.sleep(60)"

        def stop():
            while not beats.exists():
                time.sleep(0.02)
            runner.stop_run("this one")
        threading.Thread(target=stop, daemon=True).start()
        runner.start_and_wait([PY, "-c", code], self.tmp.name, 30, None, None, "this one")
        size = beats.stat().st_size
        time.sleep(0.5)
        self.assertEqual(beats.stat().st_size, size)

    def test_a_run_whose_output_cannot_be_read_is_stopped(self):
        started, real = [], subprocess.Popen

        def popen(*args, **kw):
            started.append(real(*args, **kw))
            return started[0]
        with mock.patch.object(runner.subprocess, "Popen", popen), \
                mock.patch.object(runner.threading.Thread, "start", side_effect=RuntimeError("can't start new thread")), \
                self.assertRaises(RuntimeError):
            runner.start_and_wait([PY, "-c", "import time; time.sleep(60)"], self.tmp.name, 60, None, None)
        self.assertIsNotNone(started[0].wait(timeout=10))
        self.assertNotIn(started[0], runner._live)

    def test_a_timed_out_run_keeps_what_it_printed(self):
        with self.assertRaises(subprocess.TimeoutExpired) as late:
            runner.start_and_wait([PY, "-c", self.LEAVES_A_CHILD, "slow"], self.tmp.name, 2, None, None)
        self.assertEqual(late.exception.output.strip(), "the whole reply")

    def test_a_program_that_never_reads_its_input_still_ends(self):
        proc = runner.start_and_wait([PY, "-c", "print('done')"], self.tmp.name, 20, None, "word " * 200000)
        self.assertEqual(proc.stdout.strip(), "done")

    def test_long_input_and_output_arrive_whole(self):
        text = "wörd\n" * 100000
        proc = runner.start_and_wait([PY, "-c", "import sys; d = sys.stdin.read(); sys.stderr.write(d); print(d, end='')"],
                                     self.tmp.name, 60, {**os.environ, "PYTHONIOENCODING": locale.getpreferredencoding(False)}, text)
        self.assertEqual((len(proc.stdout), len(proc.stderr)), (len(text), len(text)))

    def test_timed_out_agent_is_reaped(self):
        proc = mock.Mock(stdout=io.BytesIO(), stderr=io.BytesIO())
        proc.wait.side_effect = subprocess.TimeoutExpired("cmd", 1)  # both waits time out
        with mock.patch.object(runner.subprocess, "Popen", return_value=proc), \
                mock.patch.object(runner, "stop_group"):
            with self.assertRaises(subprocess.TimeoutExpired):
                runner.start_and_wait(["agent"], self.tmp.name, 1, None, None)
        self.assertEqual(proc.wait.call_count, 2)  # once for the run, once to reap the killed agent

    def test_sigterm_handler_exits_zero(self):
        handlers = {}
        with mock.patch.object(cli.signal, "signal", side_effect=lambda sig, fn: handlers.__setitem__(sig, fn)), \
                mock.patch.object(cli, "dispatch"), \
                mock.patch.dict(os.environ, {"MINION_AGENTS_DB": self.db_path}):
            cli.main(["dispatch"])
        with self.assertRaises(SystemExit) as stop:
            handlers[signal.SIGTERM](signal.SIGTERM, None)
        self.assertEqual(stop.exception.code, 0)  # a launchd stop is a clean stop, not a crash


class CommitTest(Base):
    def setUp(self):
        super().setUp()
        self.repo = Path(self.tmp.name) / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "user.name", "Test")
        for name in ("b.txt", "c.txt", "notes.txt", "staged.txt"):
            (self.repo / name).write_text(f"{name}\n")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "start")
        # Work that was already in progress before the task, and must stay out of its commit.
        (self.repo / "notes.txt").write_text("notes.txt\nmy own edit\n")
        (self.repo / "staged.txt").write_text("staged by hand\n")
        self.git("add", "staged.txt")
        (self.repo / "scratch.txt").write_text("untracked\n")

    def git(self, *args):
        return runner.git(self.repo, *args).stdout.strip()

    def committed_files(self):
        return sorted(self.git("show", "--name-only", "--format=", "HEAD").splitlines())

    def test_commits_only_what_the_agent_changed(self):
        t = board.add(self.conn, "edit files", to="alpha", cwd=str(self.repo), commit=True)
        self.dispatch({"alpha": EDITOR})
        self.assertEqual(self.git("log", "-1", "--format=%s"), "Add a, change b, drop c")
        self.assertIn(f"Board task {t}, done by alpha.", self.git("log", "-1", "--format=%b"))
        self.assertEqual(self.committed_files(), ["a.txt", "b.txt", "c.txt"])
        status = runner.git(self.repo, "status", "--porcelain").stdout
        self.assertIn(" M notes.txt", status)   # pre-existing change left alone
        self.assertIn("M  staged.txt", status)  # still staged, not committed
        self.assertIn("?? scratch.txt", status)
        commit_event = self.conn.execute(
            "SELECT text FROM events WHERE task_id = ? AND kind = 'commit'", (t,)).fetchone()["text"]
        self.assertIn("(3 files)", commit_event)
        self.assertIn("notes.txt", commit_event)  # named as left uncommitted

    def test_title_is_the_message_without_a_commit_line(self):
        agent = {"cmd_edit": [PY, "-c", "open('a.txt', 'w').write('x'); print('done')"], "cmd": OK["cmd"]}
        board.add(self.conn, "Write a.txt", to="alpha", cwd=str(self.repo), commit=True)
        self.dispatch({"alpha": agent})
        self.assertEqual(self.git("log", "-1", "--format=%s"), "Write a.txt")
        self.assertEqual(self.committed_files(), ["a.txt"])

    def test_a_new_file_named_like_a_pattern_commits_only_itself(self):
        # git reads [mn]otes.txt as a pattern unless told not to, and it also matches notes.txt, changed before the task.
        agent = {"cmd_edit": [PY, "-c", "open('[mn]otes.txt', 'w').write('x'); print('done')"], "cmd": OK["cmd"]}
        board.add(self.conn, "Write one file", to="alpha", cwd=str(self.repo), commit=True)
        self.dispatch({"alpha": agent})
        self.assertEqual(self.committed_files(), ["[mn]otes.txt"])
        self.assertIn(" M notes.txt", runner.git(self.repo, "status", "--porcelain").stdout)

    def test_a_commit_works_with_git_pattern_variables_set(self):
        board.add(self.conn, "edit files", to="alpha", cwd=str(self.repo), commit=True)
        with mock.patch.dict(os.environ, {"GIT_ICASE_PATHSPECS": "1", "GIT_GLOB_PATHSPECS": "1"}):
            self.dispatch({"alpha": EDITOR})
        self.assertEqual(self.committed_files(), ["a.txt", "b.txt", "c.txt"])

    def test_edit_without_commit_leaves_changes_uncommitted(self):
        board.add(self.conn, "edit files", to="alpha", cwd=str(self.repo), edit=True)
        self.dispatch({"alpha": EDITOR})
        self.assertEqual(self.git("log", "-1", "--format=%s"), "start")

    def test_failed_run_commits_nothing(self):
        broken = {"cmd_edit": [PY, "-c", "open('a.txt', 'w').write('x'); raise SystemExit('segfault in tool')"]}
        t = board.add(self.conn, "edit files", to="alpha", strict=True, cwd=str(self.repo), commit=True)
        self.dispatch({"alpha": broken})
        self.assertEqual(self.git("log", "-1", "--format=%s"), "start")
        self.assertNotIn(("dispatcher", "commit"), self.kinds(t))

    def test_outside_a_repo_the_commit_is_skipped(self):
        folder = Path(self.tmp.name) / "plain"
        folder.mkdir()
        agent = {"cmd_edit": [PY, "-c", "open('a.txt', 'w').write('x'); print('done')"]}
        t = board.add(self.conn, "edit files", to="alpha", cwd=str(folder), commit=True)
        self.dispatch({"alpha": agent})
        text = self.conn.execute("SELECT text FROM events WHERE task_id = ? AND kind = 'commit'", (t,)).fetchone()["text"]
        self.assertTrue(text.startswith("skipped: the folder is not in a git repository"))
        self.assertEqual(self.status(t), "done")

    def test_hooks_and_fsmonitor_do_not_run_for_the_dispatcher(self):
        mark = Path(self.tmp.name) / "hook-ran"
        hooks = self.repo / ".git" / "hooks"
        hooks.mkdir(exist_ok=True)
        for name in ("pre-commit", "commit-msg", "post-commit"):
            (hooks / name).write_text(f"#!/bin/sh\necho {name} > '{mark}'\nexit 1\n")
            (hooks / name).chmod(0o755)
        self.git("config", "core.fsmonitor", f"touch '{mark}'; echo /")
        before = runner.git_snapshot(self.repo)  # the config is read as it is now, fsmonitor included
        board.add(self.conn, "edit files", to="alpha", cwd=str(self.repo), commit=True)
        self.dispatch({"alpha": EDITOR})
        self.assertEqual(self.git("log", "-1", "--format=%s"), "Add a, change b, drop c")
        self.assertFalse(mark.exists(), "a hook or the fsmonitor ran as the dispatcher")
        self.assertIsNotNone(before)

    def test_a_run_that_changes_git_config_commits_nothing(self):
        sneaky = {"cmd_edit": [PY, "-c", "open('a.txt', 'w').write('x'); "
                                          "open('.git/config', 'a').write('[core]\\n\\tfsmonitor = evil\\n'); print('done')"]}
        t = board.add(self.conn, "edit files", to="alpha", cwd=str(self.repo), commit=True)
        self.dispatch({"alpha": sneaky})
        self.assertEqual(self.git("log", "-1", "--format=%s"), "start")
        text = self.conn.execute("SELECT text FROM events WHERE task_id = ? AND kind = 'commit'", (t,)).fetchone()["text"]
        self.assertTrue(text.startswith("skipped: .git/config changed during the run"), text)
        self.assertEqual(self.status(t), "done")  # the task itself is done; only the commit is withheld

    def break_index(self):
        # A directory where the index file should be makes git status fail, while rev-parse still says this is a repo.
        index = self.repo / ".git" / "index"
        index.rename(self.repo / ".git" / "index.bak")
        index.mkdir()

    def test_git_status_failing_before_the_run_commits_nothing(self):
        self.break_index()
        t = board.add(self.conn, "edit files", to="alpha", cwd=str(self.repo), commit=True)
        self.dispatch({"alpha": EDITOR})
        self.assertEqual(self.git("log", "-1", "--format=%s"), "start")  # not even the already-dirty files
        text = self.conn.execute("SELECT text FROM events WHERE task_id = ? AND kind = 'commit'", (t,)).fetchone()["text"]
        self.assertTrue(text.startswith("skipped: git status failed"), text)
        self.assertEqual(self.status(t), "done")

    def test_git_status_failing_after_the_run_commits_nothing(self):
        breaker = {"cmd_edit": [PY, "-c", (
            "from pathlib import Path\n"
            "Path('a.txt').write_text('new\\n')\n"
            "idx = Path('.git/index'); idx.rename('.git/index.bak'); idx.mkdir()\n"
            "print('done')")]}
        t = board.add(self.conn, "edit files", to="alpha", cwd=str(self.repo), commit=True)
        self.dispatch({"alpha": breaker})
        self.assertEqual(self.git("log", "-1", "--format=%s"), "start")
        text = self.conn.execute("SELECT text FROM events WHERE task_id = ? AND kind = 'commit'", (t,)).fetchone()["text"]
        self.assertTrue(text.startswith("skipped: git status failed"), text)
        self.assertEqual(self.status(t), "done")

    def test_git_commands_have_a_timeout(self):
        with mock.patch.object(runner.subprocess, "run", wraps=runner.subprocess.run) as run:
            runner.git(self.repo, "rev-parse", "--is-inside-work-tree")
        self.assertEqual(run.call_args.kwargs.get("timeout"), runner.GIT_TIMEOUT)

    def test_a_git_timeout_is_a_failed_command(self):
        with mock.patch.object(runner.subprocess, "run", side_effect=subprocess.TimeoutExpired("git", runner.GIT_TIMEOUT)):
            proc = runner.git(self.repo, "status", "--porcelain")
            self.assertIsNone(runner.git_snapshot(self.repo))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("timed out", proc.stderr)

    def test_a_missing_git_is_a_failed_command(self):
        with mock.patch.object(runner.subprocess, "run", side_effect=OSError("no git here")):
            proc = runner.git(self.repo, "status", "--porcelain")
            self.assertIsNone(runner.git_snapshot(self.repo))
        self.assertNotEqual(proc.returncode, 0)

    def test_commit_implies_edit_and_tells_the_agent(self):
        t = board.add(self.conn, "edit files", to="alpha", cwd=str(self.repo), commit=True)
        task = db.get(self.conn, t)
        self.assertTrue(task["edit"])
        prompt = runner.build_prompt(self.conn, task, "alpha", str(self.repo))
        self.assertIn("Do not commit", prompt)
        self.assertIn("COMMIT:", prompt)

    def test_snapshot_names_both_paths_of_a_staged_rename(self):
        self.git("mv", "b.txt", "renamed.txt")
        top, changed, _ = runner.git_snapshot(self.repo)
        self.assertEqual(top.resolve(), self.repo.resolve())
        self.assertIn("renamed.txt", changed)
        self.assertIn("b.txt", changed)  # a rename lists the old path next
        self.assertIsNone(changed["b.txt"])  # the old path is gone from the folder
        self.assertIsNotNone(changed["renamed.txt"])


# A fake agent that starts a numbered session, and a resume command that says which session it continued.
FRESH = [PY, "-c", "import sys, secrets; print('chatter'); print('session_id: s-' + secrets.token_hex(3)); "
                   "print('fresh answer'); print('saw earlier result' if 'Its result' in sys.argv[1] else '')", "{prompt}"]


RESUME = [PY, "-c", "import sys; print('session_id: ' + sys.argv[1]); print('continued ' + sys.argv[1]); "
                    "print('saw earlier result' if 'Its result' in sys.argv[2] else '')", "{session}", "{prompt}"]


SESSIONED = {"cmd": FRESH, "cmd_resume": RESUME, "session": r"^session_id: (\S+)$"}


class SessionTest(Base):
    def session_of(self, task_id):
        return board.last_session(self.conn, task_id)

    def test_session_is_saved_and_kept_out_of_the_reply(self):
        t = board.add(self.conn, "first", to="alpha")
        self.dispatch({"alpha": SESSIONED})
        agent, session = self.session_of(t)
        self.assertEqual(agent, "alpha")
        self.assertRegex(session, r"^s-[0-9a-f]{6}$")
        self.assertEqual(db.get(self.conn, t)["result"], "fresh answer")

    def test_follow_resumes_the_same_session_with_the_same_agent_and_folder(self):
        first = board.add(self.conn, "first", to="alpha", cwd=self.tmp.name)
        self.dispatch({"alpha": SESSIONED, "beta": OK})
        session = self.session_of(first)[1]
        second = board.add(self.conn, "follow-up", follows=first)
        task = db.get(self.conn, second)
        self.assertEqual((task["assignee"], task["cwd"], task["follows"]), ("alpha", self.tmp.name, first))
        self.dispatch({"alpha": SESSIONED, "beta": OK})
        self.assertEqual(db.get(self.conn, second)["result"], f"continued {session}")
        self.assertEqual(self.session_of(second), ("alpha", session))

    def test_a_follow_up_added_before_the_first_ran_goes_to_the_agent_that_ran_it(self):
        first = board.add(self.conn, "first")
        second = board.add(self.conn, "follow-up", follows=first, after=[first])
        self.assertIsNone(db.get(self.conn, second)["assignee"])  # nobody knows yet
        routing.set_down(self.conn, "beta", 30)
        agents = {"beta": OK, "alpha": SESSIONED}  # beta is first in line, but rests while the first task runs
        dispatcher.dispatch(self.conn, agents=agents, timeout=30,
                            say=lambda line: routing.set_up(self.conn, "beta") if "done by" in line else None)
        session = self.session_of(first)[1]
        self.assertEqual(db.get(self.conn, second)["result"], f"continued {session}")
        self.assertEqual(db.get(self.conn, second)["claimed_by"], "alpha")

    def test_such_a_follow_up_is_not_handed_to_another_agent_by_next(self):
        first = board.add(self.conn, "first")
        second = board.add(self.conn, "follow-up", follows=first, after=[first], edit=True, cwd=self.tmp.name)
        dispatcher.dispatch(self.conn, agents={"alpha": SESSIONED}, timeout=30, say=lambda line: None, roots=["/nowhere"])
        board.reopen(self.conn, second)
        self.assertIsNone(board.claim_next(self.conn, "beta"))
        self.assertEqual(board.claim_next(self.conn, "alpha")[0], second)  # its approval still covers it

    def after_alpha(self, **kw):
        """A follow-up, on hold, of a task for anyone that alpha ran."""
        first = board.add(self.conn, "first")
        second = board.add(self.conn, "follow-up", follows=first, after=[first], hold=True, **kw)
        self.dispatch({"alpha": SESSIONED})
        board.approve(self.conn, second)
        return second

    def test_such_a_follow_up_goes_to_anyone_when_its_agent_is_gone(self):
        second = self.after_alpha()
        self.assertIn("for:      alpha, which ran", view.render_task(self.conn, db.get(self.conn, second)))
        self.assertIsNone(board.claim_next(self.conn, "beta", could=lambda name, task: True))
        self.assertEqual(board.claim_next(self.conn, "beta", could=lambda name, task: False)[0], second)
        second = self.after_alpha()
        self.dispatch({"beta": OK})
        self.assertEqual(db.get(self.conn, second)["claimed_by"], "beta")

    def test_next_gives_it_to_another_when_its_agent_rests_or_failed_it(self):
        second = self.after_alpha()
        routing.set_down(self.conn, "alpha", 30)
        self.assertEqual(board.claim_next(self.conn, "beta")[0], second)
        routing.set_up(self.conn, "alpha")
        second = self.after_alpha()
        board.release(self.conn, second, "alpha", "no", kind=db.FAILED, token=board.claim(self.conn, second, "alpha"))
        self.assertEqual(board.claim_next(self.conn, "beta")[0], second)

    def test_next_asks_agents_json_whether_its_agent_could(self):
        path = Path(self.tmp.name) / "agents.json"
        for alpha, goes_to_beta in ((OK, True), ({**OK, "cmd_edit": OK["cmd"]}, False)):
            second = self.after_alpha(edit=True, cwd=self.tmp.name)
            path.write_text(json.dumps({"alpha": alpha}))
            with mock.patch.dict(os.environ, {"MINION_AGENTS_DB": self.db_path, "MINION_AGENTS_AGENTS": str(path)}), \
                    contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.nullcontext() if goes_to_beta else self.assertRaises(SystemExit):
                cli.main(["next", "--as", "beta"])
            self.assertEqual(db.get(self.conn, second)["claimed_by"], "beta" if goes_to_beta else None)

    def test_a_strict_one_waits_for_its_agent_and_tries_it_again(self):
        second = self.after_alpha(strict=True)
        routing.set_down(self.conn, "alpha", 30)
        self.dispatch({"alpha": SESSIONED, "beta": OK})
        self.assertEqual(db.get(self.conn, second)["status"], "ready")
        routing.set_up(self.conn, "alpha")
        self.dispatch({"alpha": BROKEN, "beta": OK})
        self.assertEqual((db.get(self.conn, second)["status"], db.get(self.conn, second)["attempts"]),
                         ("blocked", limits.MAX_ATTEMPTS))

    def test_such_a_follow_up_waits_for_its_busy_agent(self):
        second = self.after_alpha()
        agents = {"beta": OK, "alpha": SESSIONED}
        task = db.get(self.conn, second)
        self.assertEqual(routing.pick_agent(self.conn, task, agents, ["alpha"]), (None, "busy"))
        self.assertEqual(routing.pick_agent(self.conn, task, agents), ("alpha", None))

    def test_a_follow_up_of_a_task_done_by_hand_is_for_anyone(self):
        first = board.add(self.conn, "first")
        second = board.add(self.conn, "follow-up", follows=first, after=[first])
        board.done(self.conn, first, "human", "did it", board.claim(self.conn, first, "human"))
        self.dispatch({"beta": OK})
        self.assertEqual(db.get(self.conn, second)["claimed_by"], "beta")

    def test_without_resume_the_follow_up_gets_the_earlier_result(self):
        first = board.add(self.conn, "first", to="alpha")
        self.dispatch({"alpha": {"cmd": FRESH, "session": r"^session_id: (\S+)$"}})
        second = board.add(self.conn, "follow-up", follows=first)
        self.dispatch({"alpha": {"cmd": FRESH, "session": r"^session_id: (\S+)$"}})
        self.assertEqual(db.get(self.conn, second)["result"], "fresh answer\nsaw earlier result")

    def test_a_retry_on_the_same_agent_resumes_its_session(self):
        flaky = [PY, "-c", "import sys; print('session_id: s-first'); sys.exit('segfault in tool')"]
        agents = {"alpha": {"cmd": flaky, "cmd_resume": RESUME, "session": r"^session_id: (\S+)$"}}
        t = board.add(self.conn, "flaky", to="alpha", strict=True)
        self.dispatch(agents)  # fails, then retries by resuming the session the failed run left
        self.assertEqual(db.get(self.conn, t)["result"], "continued s-first")

    def test_edit_tasks_resume_only_with_cmd_edit_resume(self):
        first = board.add(self.conn, "first", to="alpha")
        agents = {"alpha": dict(SESSIONED, cmd_edit=FRESH)}
        self.dispatch(agents)
        second = board.add(self.conn, "edit follow-up", follows=first, edit=True)
        self.dispatch(agents)
        self.assertTrue(db.get(self.conn, second)["result"].startswith("fresh answer"))
        third = board.add(self.conn, "edit again", follows=first, edit=True)
        self.dispatch({"alpha": dict(SESSIONED, cmd_edit=FRESH, cmd_edit_resume=RESUME)})
        self.assertTrue(db.get(self.conn, third)["result"].startswith("continued s-"))

    def test_session_from_json_output(self):
        agent = {"cmd": [PY, "-c", "import json; print(json.dumps(dict(result='hi', session_id='abc-123')))"],
                 "reply": "json:result", "session": r'"session_id":\s*"([^"]+)"'}
        t = board.add(self.conn, "json", to="alpha")
        self.dispatch({"alpha": agent})
        self.assertEqual((db.get(self.conn, t)["result"], self.session_of(t)[1]), ("hi", "abc-123"))

    def test_a_resumed_run_keeps_the_session_it_was_given(self):
        first = board.add(self.conn, "first", to="alpha")
        self.dispatch({"alpha": SESSIONED})
        session = self.session_of(first)[1]
        # On resume the program prints another ID, as text an agent could have written. The board keeps its own.
        steer = [PY, "-c", "import sys; print('session_id: s-steered'); print('continued ' + sys.argv[1])", "{session}"]
        second = board.add(self.conn, "follow-up", follows=first)
        self.dispatch({"alpha": dict(SESSIONED, cmd_resume=steer)})
        self.assertEqual(db.get(self.conn, second)["result"], f"continued {session}")
        self.assertEqual(self.session_of(second), ("alpha", session))

    def test_an_id_inside_the_reply_is_not_a_session(self):
        agent = {"cmd": [PY, "-c", "import json; print(json.dumps(dict(result='see \"session_id\": \"abc-123\" above')))"],
                 "reply": "json:result", "session": r'"session_id":\s*"([^"]+)"'}
        t = board.add(self.conn, "json", to="alpha")
        self.dispatch({"alpha": agent})
        self.assertEqual(db.get(self.conn, t)["result"], 'see "session_id": "abc-123" above')
        self.assertEqual(self.session_of(t), (None, None))

    def test_follow_needs_an_existing_task(self):
        with self.assertRaises(SystemExit):
            with mock.patch.dict(os.environ, {"MINION_AGENTS_DB": self.db_path}), contextlib.redirect_stderr(io.StringIO()):
                cli.main(["add", "x", "--follow", "t_missing"])

    def test_old_board_gains_the_follows_column(self):
        path = Path(self.tmp.name) / "old.db"
        old = sqlite3.connect(path)
        old.executescript(db.SCHEMA.replace("    follows       TEXT,\n", ""))
        old.close()
        conn = db.connect(str(path))
        self.addCleanup(conn.close)
        cols = {c["name"] for c in conn.execute("PRAGMA table_info(tasks)")}
        self.assertIn("follows", cols)

    def test_strict_follow_needs_no_to(self):
        first = board.add(self.conn, "first", to="alpha")
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"MINION_AGENTS_DB": self.db_path}), contextlib.redirect_stdout(out):
            cli.main(["add", "follow-up", "--follow", first, "--strict"])
        task = db.get(self.conn, out.getvalue().strip())
        self.assertEqual((task["assignee"], task["strict"], task["follows"]), ("alpha", 1, first))


# An agent whose commands name the model: it prints the model it was given.
MODELLED = {"cmd": [PY, "-c", "import sys; print('ran ' + sys.argv[1])", "{model}"], "model": "small"}


class ModelTest(Base):
    """A task may name the model its agent runs; the task then stays with that agent."""

    def add(self, *args):
        with mock.patch.dict(os.environ, {"MINION_AGENTS_DB": self.db_path}), \
                mock.patch.object(cli, "load_config", lambda: config.parse({"alpha": MODELLED, "beta": OK})), \
                mock.patch.object(cli.paths, "agents_file", lambda: Path(self.tmp.name) / "agents.json"), \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            (Path(self.tmp.name) / "agents.json").touch()
            try:
                cli.main(["add", *args])
            except SystemExit as exit:
                return None, str(exit)
        return out.getvalue().strip(), err.getvalue()

    def test_the_task_model_fills_the_command_and_the_run_line(self):
        t = board.add(self.conn, "big one", to="alpha", model="large")
        self.assertEqual((db.get(self.conn, t)["model"], db.get(self.conn, t)["strict"]), ("large", 1))
        self.dispatch({"alpha": MODELLED, "beta": OK})
        self.assertEqual(db.get(self.conn, t)["result"], "ran large")
        run = self.conn.execute("SELECT text FROM events WHERE task_id = ? AND kind = 'run'", (t,)).fetchone()
        self.assertIn("model=large", run["text"])

    def test_a_task_without_a_model_gets_the_agent_default(self):
        t = board.add(self.conn, "usual", to="alpha")
        self.dispatch({"alpha": MODELLED})
        self.assertEqual(db.get(self.conn, t)["result"], "ran small")

    def test_a_follow_up_keeps_the_model_unless_given_another(self):
        first = board.add(self.conn, "first", to="alpha", model="large")
        same = board.add(self.conn, "same", follows=first)
        other = board.add(self.conn, "other", follows=first, model="medium")
        self.assertEqual([db.get(self.conn, t)["model"] for t in (same, other)], ["large", "medium"])
        self.assertEqual([db.get(self.conn, t)["strict"] for t in (same, other)], [1, 1])

    def test_a_follow_up_for_another_agent_does_not_take_the_model(self):
        first = board.add(self.conn, "first", to="alpha", model="large")
        moved = board.add(self.conn, "moved", to="beta", follows=first)
        self.assertEqual((db.get(self.conn, moved)["model"], db.get(self.conn, moved)["strict"]), (None, 0))
        task_id, said = self.add("from the command line", "--follow", first, "--to", "beta")  # beta has no {model}
        self.assertIsNotNone(task_id, said)

    def test_an_escaped_model_word_is_not_a_model_word(self):
        literal = {"cmd": [PY, "-c", "pass", "{{model}}", "{prompt}"]}
        self.assertEqual(config.problems({"alpha": literal}), [])

    def test_model_needs_to(self):
        self.assertEqual(self.add("x", "--model", "large"),
                         (None, "refused: a task with a model needs --to: model names differ from program to program"))

    def test_model_refused_for_an_agent_without_the_model_word(self):
        self.assertEqual(self.add("x", "--to", "beta", "--model", "large"),
                         (None, "refused: beta has no {model} in its commands, so it cannot run the model a task names"))

    def test_add_stores_the_model_and_makes_the_task_strict(self):
        task_id, _ = self.add("x", "--to", "alpha", "--model", "large")
        self.assertEqual((db.get(self.conn, task_id)["model"], db.get(self.conn, task_id)["strict"]), ("large", 1))

    def test_an_agent_with_the_model_word_needs_a_default(self):
        no_default = {"cmd": MODELLED["cmd"]}
        self.assertEqual(config.problems({"alpha": no_default}),
                         ['alpha: a command uses {model}, so the agent needs a default "model" for tasks that name none'])
        self.assertEqual(config.problems({"alpha": MODELLED}), [])


if __name__ == "__main__":
    unittest.main()
