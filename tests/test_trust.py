"""What an agent may write (board.db, runs/, its own repository) must not make the dispatcher act as the person.

An agent held by examples/confine.sh can still write those, and so can any agent that runs as you. Each test
plants something there and checks that the dispatcher, which runs outside every limit, does not act on it.
"""
import os
import shutil
import subprocess
import unittest
from pathlib import Path
from unittest import mock
from minion_agents import board, cli, config, db, dispatcher, paths, runner
from tests.support import OK, PY, Base

LINKS = os.name != "nt"  # making a link needs a special right on Windows


def acts(code):
    """An agent that runs `code` for read and edit tasks alike."""
    return {"cmd": [PY, "-c", code], "cmd_edit": [PY, "-c", code]}


class TrustBase(Base):
    def setUp(self):
        super().setUp()
        self.dir = Path(self.tmp.name)
        self.mark = self.dir / "ran.txt"
        self.touch = f'"{PY}" -c "open(r\'{self.mark}\', \'a\').write(\'x\')"'

    def run_pass(self, agent=OK, **kw):
        self.said = []
        dispatcher.dispatch(self.conn, agents={"a": agent}, timeout=30, say=self.said.append, **kw)


class ChecksTest(TrustBase):
    """The board says which check a task waits on; only the checks folder, which no agent may write, lets it run."""

    def last_line(self):
        return self.conn.execute("SELECT last_line FROM task_checks").fetchone()[0]

    def test_a_check_written_straight_to_the_board_does_not_run(self):
        t = board.add(self.conn, "plain")
        self.conn.execute("INSERT INTO task_checks (task_id, cmd) VALUES (?, ?)", (t, self.touch))
        self.run_pass()
        self.assertFalse(self.mark.exists())
        self.assertEqual(self.status(t), "ready")
        self.assertIn("not run", self.last_line())
        self.assertEqual(board.approve(self.conn, t), "checks")  # a person can still let the task go
        self.run_pass()
        self.assertEqual((self.status(t), self.mark.exists()), ("done", False))

    def test_a_check_changed_on_the_board_does_not_run(self):
        board.add(self.conn, "build", until=["echo ok"])
        self.conn.execute("UPDATE task_checks SET cmd = ?", (self.touch,))
        self.run_pass()
        self.assertFalse(self.mark.exists())

    def test_a_check_does_not_run_in_a_folder_changed_on_the_board(self):
        """`make check` means the person's folder: run in an agent's folder, it is the agent's command."""
        mine, theirs = self.dir / "mine", self.dir / "theirs"
        mine.mkdir(), theirs.mkdir()
        t = board.add(self.conn, "build", cwd=str(mine), until=[self.touch])
        self.conn.execute("UPDATE tasks SET cwd = ?", (str(theirs),))
        self.run_pass()
        self.assertFalse(self.mark.exists())
        self.conn.execute("UPDATE tasks SET cwd = ?", (str(mine),))
        self.run_pass()
        self.assertEqual((self.mark.exists(), self.status(t)), (True, "done"))

    def test_a_check_moved_to_another_task_does_not_run(self):
        board.add(self.conn, "build", until=[self.touch], hold=True)
        other = board.add(self.conn, "other")
        self.conn.execute("UPDATE task_checks SET task_id = ?", (other,))
        self.run_pass()
        self.assertFalse(self.mark.exists())

    def test_no_task_is_added_when_its_check_cannot_be_kept(self):
        (self.dir / "checks").write_text("")  # what an agent that may not write there runs into
        with self.assertRaises(OSError):
            board.add(self.conn, "build", until=["echo ok"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0)
        with mock.patch.dict(os.environ, {"MINION_AGENTS_DB": self.db_path}), self.assertRaises(SystemExit) as stop:
            cli.main(["add", "build", "--until", "echo ok"])
        self.assertIn("refused", str(stop.exception))

    @unittest.skipUnless(LINKS, "needs links")
    def test_a_link_in_place_of_the_board_does_not_bring_its_own_checks(self):
        theirs = self.dir / "theirs"
        other = db.connect(str(theirs / "board.db"))
        t = board.add(other, "x", until=[self.touch])
        other.close()
        (self.dir / "mine").mkdir()
        (self.dir / "mine" / "board.db").symlink_to(theirs / "board.db")
        conn = db.connect(str(self.dir / "mine" / "board.db"))
        self.addCleanup(conn.close)
        self.assertEqual(db.board_dir(conn), self.dir / "mine")
        dispatcher.dispatch(conn, agents={"a": OK}, timeout=30, say=lambda line: None)
        self.assertEqual((self.mark.exists(), db.get(conn, t)["status"]), (False, "ready"))

    def test_delete_forgets_the_checks(self):
        ids = board.fan_out(self.conn, "x", "brief", ["a", "b"], until=["one", "two"])
        self.assertEqual(len(list((self.dir / "checks").iterdir())), 4)
        board.delete(self.conn, ids)
        self.assertEqual(list((self.dir / "checks").iterdir()), [])


class RunLogsTest(TrustBase):
    """runs/ is the agents' to write, so the dispatcher never follows a link it finds there."""

    @unittest.skipUnless(LINKS, "needs links")
    def test_a_link_in_place_of_the_log_is_replaced_not_followed(self):
        victim = self.dir / "profile"
        for make in ("os.symlink", "os.link"):
            victim.write_text("mine")
            t = board.add(self.conn, "x", to="a")
            logs = self.dir / "runs" / t
            self.run_pass(acts(f"import os; os.makedirs(r'{logs}'); {make}(r'{victim}', r'{logs / '1-a.log'}'); print('ok')"))
            self.assertEqual((victim.read_text(), self.status(t)), ("mine", "done"))
            self.assertIn("outcome: done", (logs / "1-a.log").read_text())

    @unittest.skipUnless(LINKS, "needs links")
    def test_a_link_in_place_of_a_log_folder_is_not_followed(self):
        for level in ("runs", "task"):
            away = self.dir / f"away-{level}"
            away.mkdir()
            t = board.add(self.conn, "x", to="a")
            link = self.dir / "runs" if level == "runs" else self.dir / "runs" / t
            self.run_pass(acts(f"import os; os.makedirs(os.path.dirname(r'{link}'), exist_ok=True); os.symlink(r'{away}', r'{link}'); print('ok')"))
            self.assertEqual((list(away.rglob("*")), self.status(t)), ([], "done"))
            link.unlink()

    @unittest.skipUnless(LINKS, "needs links")
    def test_delete_does_not_follow_a_link_in_place_of_runs(self):
        mine = self.dir / "home" / "Documents"
        mine.mkdir(parents=True)
        board.add(self.conn, "x")
        self.conn.execute("UPDATE tasks SET id = 'Documents'")
        (self.dir / "runs").symlink_to(self.dir / "home")
        warned = []
        board.delete(self.conn, ["Documents"], warn=warned.append)
        self.assertTrue(mine.exists())
        self.assertIn("link", warned[0])

    def test_a_task_id_that_is_a_path_is_not_run(self):
        t = board.add(self.conn, "x", to="a")
        self.conn.execute("UPDATE tasks SET id = '../../x' WHERE id = ?", (t,))
        ok = board.add(self.conn, "fine", to="a")
        self.run_pass()
        self.assertEqual((self.status("../../x"), self.status(ok)), ("ready", "done"))
        self.assertTrue([line for line in self.said if "not a plain task ID" in line], self.said)


class OptionsTest(TrustBase):
    """A session ID and a model are words on an agent's command line, so neither may be an option."""

    def test_a_session_id_that_is_an_option_is_not_passed_on(self):
        t = board.add(self.conn, "x", to="a")
        self.conn.execute("INSERT INTO events (task_id, agent, kind, text, at) VALUES (?, 'a', 'session', '--no-limits', 1)", (t,))
        show = "import sys; print('got', sys.argv[1:])"
        self.run_pass({"cmd": [PY, "-c", show], "cmd_resume": [PY, "-c", show, "{session}"], "session": r"session: (\S+)"})
        self.assertEqual(db.get(self.conn, t)["result"], "got []")  # started fresh

    def test_a_model_that_is_an_option_is_refused(self):
        with self.assertRaisesRegex(ValueError, "model"):
            board.check_new_task(self.conn, to="a", model="--no-limits")
        t = board.add(self.conn, "x", to="a", model="fine")
        self.conn.execute("UPDATE tasks SET model = '--no-limits'")
        self.run_pass({"cmd": [PY, "-c", "print('ran')", "{model}"], "model": "m"})
        self.assertEqual((self.status(t), db.get(self.conn, t)["result"]), ("blocked", None))
        self.assertTrue(config.problems({"a": {"cmd": ["x", "{model}"], "model": "--no-limits"}}))


@unittest.skipUnless(shutil.which("git"), "needs git")
class RepositoryTest(TrustBase):
    """The task's repository is the agent's to write, so nothing its own config names may run in the dispatcher's git."""

    def git(self, repo, *args):
        return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()

    def repo(self, path):
        path.mkdir()
        self.git(path, "init", "-q")
        self.git(path, "config", "user.email", "test@example.com")
        self.git(path, "config", "user.name", "Test")
        (path / "f.txt").write_text("one\n")
        self.git(path, "add", ".")
        self.git(path, "commit", "-q", "-m", "start")
        return path

    def plant(self, repo):
        (repo / ".gitattributes").write_text("*.txt filter=x\n")
        self.git(repo, "config", "filter.x.clean", self.touch.replace("\\", "/"))
        (repo / "f.txt").write_text("two\n")

    def commit_event(self):
        row = self.conn.execute("SELECT text FROM events WHERE kind = 'commit' ORDER BY id DESC").fetchone()
        return row and row["text"]

    def test_a_filter_in_the_repository_config_does_not_run(self):
        repo = self.repo(self.dir / "repo")
        self.plant(repo)
        self.mark.unlink(missing_ok=True)
        t = board.add(self.conn, "x", to="a", cwd=str(repo), commit=True)
        self.run_pass(acts("print('ok')"))
        self.assertEqual((self.mark.exists(), self.status(t)), (False, "done"))
        self.assertIn("filter.x.clean", self.commit_event())

    def test_a_filter_the_agent_adds_during_its_run_does_not_run(self):
        repo = self.repo(self.dir / "repo")
        board.add(self.conn, "x", to="a", cwd=str(repo), commit=True)
        command = self.touch.replace("\\", "/")
        self.run_pass(acts("import subprocess; open('.gitattributes', 'w').write('*.txt filter=x'); "
                           f"subprocess.run(['git', 'config', 'filter.x.clean', {command!r}]); "
                           "open('f.txt', 'w').write('two'); print('ok')"))
        self.assertFalse(self.mark.exists())
        self.assertIn("skipped", self.commit_event())

    def test_a_filter_in_an_included_file_or_a_nested_repository_does_not_run(self):
        repo = self.repo(self.dir / "repo")
        nested = self.repo(repo / "nested")
        self.git(repo, "add", "nested")
        self.git(repo, "commit", "-q", "-m", "nested")
        self.plant(nested)
        self.mark.unlink(missing_ok=True)
        t = board.add(self.conn, "x", to="a", cwd=str(repo), commit=True)
        self.run_pass(acts("print('ok')"))
        self.assertEqual((self.mark.exists(), self.status(t)), (False, "done"))
        (repo / "more").write_text('[filter "y"]\n\tprocess = whatever\n')
        self.git(repo, "config", "include.path", "../more")
        self.assertIn("filter.y.process", runner.git_snapshot(repo))

    @unittest.skipIf(os.name == "nt", "the planted program is a shell script")
    def test_a_missing_object_is_not_fetched(self):
        repo = self.repo(self.dir / "repo")
        program = self.dir / "fetch.sh"
        program.write_text(f"#!/bin/sh\ntouch '{self.mark}'\nexit 1\n")
        program.chmod(0o755)
        for key, value in (("core.repositoryformatversion", "1"), ("extensions.partialClone", "o"),
                           ("remote.o.url", str(self.dir)), ("remote.o.promisor", "true"), ("remote.o.uploadpack", str(program))):
            self.git(repo, "config", key, value)
        tree = self.git(repo, "rev-parse", "HEAD^{tree}")
        (repo / ".git" / "objects" / tree[:2] / tree[2:]).unlink()
        self.assertIsNone(runner.git_snapshot(repo))
        self.assertFalse(self.mark.exists())

    def test_programs_in_the_repository_config_stop_the_commit(self):
        repo = self.repo(self.dir / "repo")
        for key in ("lfs.extension.x.clean", "gpg.program", "gpg.ssh.program", "gpg.ssh.defaultKeyCommand"):
            self.git(repo, "config", key, "whatever")
            self.assertIn(key.lower(), runner.git_snapshot(repo).lower())
            self.git(repo, "config", "--unset", key)

    def test_git_lfs_set_up_for_one_repository_still_commits(self):
        repo = self.repo(self.dir / "repo")
        for key, value in (("clean", "git-lfs clean -- %f"), ("smudge", "git-lfs smudge -- %f"), ("process", "git-lfs filter-process")):
            self.git(repo, "config", f"filter.lfs.{key}", value)
        t = board.add(self.conn, "x", to="a", cwd=str(repo), commit=True)
        self.run_pass(acts("open('new.md', 'w').write('x'); print('COMMIT: Add new')"))
        self.assertEqual((self.status(t), self.git(repo, "log", "-1", "--format=%s")), ("done", "Add new"))

    def test_a_commit_task_stays_inside_the_roots_whatever_its_level(self):
        repo = self.repo(self.dir / "repo")
        t = board.add(self.conn, "x", to="a", cwd=str(repo))
        self.conn.execute("UPDATE tasks SET commit_changes = 1")  # no edit level, so it looks like a read task
        self.run_pass(roots=[str(self.dir / "code")])
        self.assertEqual(self.status(t), "blocked")


class WriteUnderTest(TrustBase):
    def test_it_writes_a_private_file_and_refuses_a_name_that_is_a_path(self):
        path = paths.write_under(self.dir, ("one", "two", "x.log"), "text")
        self.assertEqual(path.read_text(), "text")
        paths.write_under(self.dir, ("one", "two", "x.log"), "again")
        self.assertEqual(path.read_text(), "again")
        if os.name != "nt":
            self.assertEqual([oct(p.stat().st_mode & 0o777) for p in (path, path.parent)], ["0o600", "0o700"])
        for bad in ("..", ".", "", "a/b"):
            with self.assertRaises(OSError):
                paths.write_under(self.dir, ("one", bad, "x.log"), "text")


if __name__ == "__main__":
    unittest.main()
