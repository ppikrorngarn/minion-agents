"""Where files go, and how to point minion-agents elsewhere."""
import contextlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from minion_agents import cli, db, dispatcher, paths

VARS = ("MINION_AGENTS_HOME", "MINION_AGENTS_DB", "MINION_AGENTS_AGENTS", "MINION_AGENTS_LOG")


class PathsTest(unittest.TestCase):
    def env(self, **values):
        clean = {k: v for k, v in os.environ.items() if k not in VARS}
        return mock.patch.dict(os.environ, {**clean, **values}, clear=True)

    def test_tests_run_in_a_throwaway_home(self):
        self.assertIn("minion-agents-test-home-", os.environ["MINION_AGENTS_HOME"])
        self.assertEqual(paths.db_file().parent, Path(os.environ["MINION_AGENTS_HOME"]))

    def test_home_holds_all_three_files(self):
        with self.env(MINION_AGENTS_HOME="/x/home"):
            self.assertEqual(paths.db_file(), Path("/x/home/board.db"))
            self.assertEqual(paths.agents_file(), Path("/x/home/agents.json"))
            self.assertEqual(paths.log_file(), Path("/x/home/dispatch.log"))

    def test_a_single_file_variable_beats_home(self):
        with self.env(MINION_AGENTS_HOME="/x/home", MINION_AGENTS_DB="/y/other.db"):
            self.assertEqual(paths.db_file(), Path("/y/other.db"))
            self.assertEqual(paths.agents_file(), Path("/x/home/agents.json"))

    def test_log_sits_next_to_a_board_given_alone(self):
        with self.env(MINION_AGENTS_DB="/y/trial/board.db"):
            self.assertEqual(paths.log_file(), Path("/y/trial/dispatch.log"))

    def test_platform_defaults_without_variables(self):
        with self.env(HOME="/home/u", XDG_CONFIG_HOME="", XDG_DATA_HOME="", XDG_STATE_HOME=""), \
                mock.patch.object(Path, "home", return_value=Path("/home/u")):
            for platform, config, data, log in [
                ("darwin", "/home/u/Library/Application Support/minion-agents", "/home/u/Library/Application Support/minion-agents",
                 "/home/u/Library/Logs/minion-agents"),
                ("linux", "/home/u/.config/minion-agents", "/home/u/.local/share/minion-agents", "/home/u/.local/state/minion-agents"),
            ]:
                with mock.patch.object(sys, "platform", platform):
                    self.assertEqual(paths.agents_file(), Path(config) / "agents.json", platform)
                    self.assertEqual(paths.db_file(), Path(data) / "board.db", platform)
                    self.assertEqual(paths.log_file(), Path(log) / "dispatch.log", platform)

    def test_linux_follows_xdg_variables(self):
        with self.env(XDG_CONFIG_HOME="/c", XDG_DATA_HOME="/d", XDG_STATE_HOME="/s"), \
                mock.patch.object(sys, "platform", "linux"):
            self.assertEqual(paths.agents_file(), Path("/c/minion-agents/agents.json"))
            self.assertEqual(paths.db_file(), Path("/d/minion-agents/board.db"))
            self.assertEqual(paths.log_file(), Path("/s/minion-agents/dispatch.log"))

    def test_former_folders_move_to_the_new_name_once(self):
        with tempfile.TemporaryDirectory() as tmp, self.env(XDG_CONFIG_HOME=f"{tmp}/c", XDG_DATA_HOME=f"{tmp}/d",
                                                            XDG_STATE_HOME=f"{tmp}/s"), \
                mock.patch.object(sys, "platform", "linux"):
            old_board = Path(tmp, "d", paths.FORMER_APP, "board.db")
            old_board.parent.mkdir(parents=True)
            old_board.write_text("tasks")
            with mock.patch.object(paths.shutil, "which", return_value=None):
                moved, problems = paths.adopt_former_dirs()
            self.assertEqual((moved, problems), ([(old_board.parent, Path(tmp, "d", "minion-agents"))], []))
            self.assertEqual(paths.db_file().read_text(), "tasks")
            self.assertFalse(old_board.parent.exists())
            self.assertEqual(paths.adopt_former_dirs(), ([], []))

    def test_former_folder_never_overwrites_a_new_one(self):
        with tempfile.TemporaryDirectory() as tmp, self.env(XDG_CONFIG_HOME=f"{tmp}/c", XDG_DATA_HOME=f"{tmp}/d",
                                                            XDG_STATE_HOME=f"{tmp}/s"), \
                mock.patch.object(sys, "platform", "linux"):
            for app in (paths.FORMER_APP, "minion-agents"):
                Path(tmp, "d", app).mkdir(parents=True)
                Path(tmp, "d", app, "board.db").write_text(app)
            self.assertEqual(paths.adopt_former_dirs(), ([], []))
            self.assertEqual(paths.db_file().read_text(), "minion-agents")
            self.assertTrue(Path(tmp, "d", paths.FORMER_APP, "board.db").exists())

    def test_former_folders_stay_put_in_a_sandbox(self):
        with tempfile.TemporaryDirectory() as tmp, self.env(MINION_AGENTS_HOME=f"{tmp}/home", XDG_DATA_HOME=f"{tmp}/d"), \
                mock.patch.object(sys, "platform", "linux"):
            Path(tmp, "d", paths.FORMER_APP).mkdir(parents=True)
            self.assertEqual(paths.adopt_former_dirs(), ([], []))
            self.assertTrue(Path(tmp, "d", paths.FORMER_APP).exists())

    def linux_with_former_board(self, tmp):
        Path(tmp, "d", paths.FORMER_APP).mkdir(parents=True)
        return self.env(XDG_CONFIG_HOME=f"{tmp}/c", XDG_DATA_HOME=f"{tmp}/d", XDG_STATE_HOME=f"{tmp}/s")

    def test_former_folders_stay_while_the_former_command_is_installed(self):
        with tempfile.TemporaryDirectory() as tmp, self.linux_with_former_board(tmp), \
                mock.patch.object(sys, "platform", "linux"), \
                mock.patch.object(paths.shutil, "which", return_value="/bin/" + paths.FORMER_APP):
            moved, problems = paths.adopt_former_dirs()
            self.assertEqual(moved, [])
            self.assertIn("uv tool uninstall", problems[0])
            self.assertTrue(Path(tmp, "d", paths.FORMER_APP).exists())

    def test_a_failed_move_is_reported_not_raised(self):
        with tempfile.TemporaryDirectory() as tmp, self.linux_with_former_board(tmp), \
                mock.patch.object(sys, "platform", "linux"), mock.patch.object(paths.shutil, "which", return_value=None), \
                mock.patch.object(Path, "rename", side_effect=PermissionError("in use")):
            moved, problems = paths.adopt_former_dirs()
            self.assertEqual(moved, [])
            self.assertIn("could not move", problems[0])

    def test_a_board_still_open_stays_put(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as tmp, self.linux_with_former_board(tmp), \
                mock.patch.object(sys, "platform", "linux"), mock.patch.object(paths.shutil, "which", return_value=None):
            board = Path(tmp, "d", paths.FORMER_APP, "board.db")
            other = sqlite3.connect(board)
            other.execute("PRAGMA journal_mode = WAL")
            other.execute("CREATE TABLE t (x)")
            try:
                moved, problems = paths.adopt_former_dirs()
            finally:
                other.close()
            self.assertEqual(moved, [])
            self.assertIn("still in use", problems[0])
            self.assertEqual(paths.adopt_former_dirs()[0], [(board.parent, Path(tmp, "d", "minion-agents"))])

    def test_a_board_left_by_a_crashed_dispatcher_moves(self):
        import subprocess
        with tempfile.TemporaryDirectory() as tmp, self.linux_with_former_board(tmp), \
                mock.patch.object(sys, "platform", "linux"), mock.patch.object(paths.shutil, "which", return_value=None):
            board = Path(tmp, "d", paths.FORMER_APP, "board.db")
            subprocess.run([sys.executable, "-c",
                            "import os, sqlite3, sys; c = sqlite3.connect(sys.argv[1]); c.execute('PRAGMA journal_mode = WAL');"
                            "c.execute('CREATE TABLE t (x)'); c.execute('INSERT INTO t VALUES (1)'); c.commit(); os._exit(1)",
                            str(board)], check=False)
            self.assertTrue(board.with_name("board.db-shm").exists())
            moved, problems = paths.adopt_former_dirs()
            self.assertEqual((moved, problems), ([(board.parent, Path(tmp, "d", "minion-agents"))], []))
            with contextlib.closing(sqlite3.connect(paths.db_file())) as moved_board:  # Windows cannot delete an open file
                self.assertEqual(moved_board.execute("SELECT x FROM t").fetchall(), [(1,)])

    def test_a_pending_move_stops_commands_that_open_the_board(self):
        with tempfile.TemporaryDirectory() as tmp, self.linux_with_former_board(tmp), \
                mock.patch.object(sys, "platform", "linux"), \
                mock.patch.object(paths.shutil, "which", return_value="/bin/" + paths.FORMER_APP), \
                contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit):
                cli.main(["list"])
            self.assertFalse(Path(tmp, "d", "minion-agents").exists())
            cli.main(["where"])

    def test_former_variables_stop_every_command(self):
        with tempfile.TemporaryDirectory() as tmp, self.linux_with_former_board(tmp), \
                mock.patch.dict(os.environ, {paths.FORMER_APP.upper() + "_HOME": "/x"}), \
                mock.patch.object(sys, "platform", "linux"):
            self.assertEqual(paths.adopt_former_dirs(), ([], []))
            with self.assertRaises(SystemExit) as stop, contextlib.redirect_stderr(io.StringIO()):
                cli.main(["where"])
            self.assertIn("MINION_AGENTS_", str(stop.exception.code))
            self.assertTrue(Path(tmp, "d", paths.FORMER_APP).exists())

    def test_where_says_why(self):
        with self.env(MINION_AGENTS_HOME="/x/home", MINION_AGENTS_DB="/y/other.db"):
            why = {label: reason for label, _, reason in paths.describe()}
        self.assertEqual(why, {"board": "MINION_AGENTS_DB", "agents": "MINION_AGENTS_HOME", "log": "MINION_AGENTS_HOME"})

    def test_connect_makes_the_folder(self):
        with tempfile.TemporaryDirectory() as tmp, self.env(MINION_AGENTS_HOME=str(Path(tmp) / "new" / "folder")):
            db.connect().close()
            self.assertTrue((Path(tmp) / "new" / "folder" / "board.db").exists())

    @unittest.skipIf(sys.platform == "win32", "POSIX file modes")
    def test_the_boards_files_are_private(self):
        with tempfile.TemporaryDirectory() as tmp, self.env(MINION_AGENTS_HOME=str(Path(tmp) / "home")):
            home = Path(tmp) / "home"
            db.connect().close()
            self.assertEqual(home.stat().st_mode & 0o777, 0o700)
            self.assertEqual((home / "board.db").stat().st_mode & 0o777, 0o600)
            (home / "board.db").chmod(0o644)  # an old board gets tightened on the next open
            db.connect().close()
            self.assertEqual((home / "board.db").stat().st_mode & 0o777, 0o600)
            shared = Path(tmp) / "shared"
            shared.mkdir(mode=0o755)
            with self.env(MINION_AGENTS_HOME=str(shared)):
                db.connect().close()
            self.assertEqual(shared.stat().st_mode & 0o777, 0o755)  # a folder that already existed keeps its mode

    def test_home_flag_moves_every_file(self):
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, self.env(), contextlib.redirect_stdout(out):
            cli.main(["--home", tmp, "where"])
        self.assertEqual(out.getvalue().count(tmp), 3)

    def test_a_relative_home_is_the_same_board_for_an_agent_started_elsewhere(self):
        # The agent inherits the variable and starts in the task's folder, where "home" would be another folder.
        here = os.getcwd()
        self.addCleanup(os.chdir, here)
        with tempfile.TemporaryDirectory() as tmp, self.env(), contextlib.redirect_stdout(io.StringIO()):
            os.chdir(tmp)  # a real change of folder: on Windows abspath does not go through os.getcwd
            home, work = Path(tmp) / "home", Path(tmp) / "work"
            home.mkdir(), work.mkdir()
            show = [sys.executable, "-c", "import os; print(os.environ['MINION_AGENTS_HOME'])"]
            (home / "agents.json").write_text(json.dumps({"alpha": {"cmd": show}}))
            cli.main(["--home", "home", "add", "where is the board", "--cwd", str(work)])
            with mock.patch("signal.signal"):
                cli.main(["--home", "home", "dispatch"])
            conn = db.connect(home / "board.db")
            seen = conn.execute("SELECT result FROM tasks").fetchone()["result"]
            conn.close()
            os.chdir(here)  # Windows cannot remove the folder a process is in
        self.assertTrue(os.path.isabs(seen), seen)
        self.assertEqual(Path(seen).name, "home")
        with self.env(MINION_AGENTS_DB="rel/board.db", MINION_AGENTS_LOG=os.path.join("~", "x.log")):
            paths.make_absolute()
            self.assertEqual(os.environ["MINION_AGENTS_DB"], os.path.join(here, "rel", "board.db"))
            self.assertEqual(os.environ["MINION_AGENTS_LOG"], os.path.join(os.path.expanduser("~"), "x.log"))
            self.assertNotIn("MINION_AGENTS_HOME", os.environ)

    def test_a_path_through_a_link_still_names_the_same_folder(self):
        # link/../board is next to the folder the link points at, not next to the link.
        up = os.path.join("link", "..", "board")
        with self.env(MINION_AGENTS_HOME=up, MINION_AGENTS_DB=os.path.abspath("link") + os.sep + os.path.join("..", "b.db")):
            whole = os.environ["MINION_AGENTS_DB"]
            paths.make_absolute()
            self.assertEqual(os.environ["MINION_AGENTS_HOME"], os.path.join(os.getcwd(), up))
            self.assertEqual(os.environ["MINION_AGENTS_DB"], whole)

    def test_a_full_path_works_when_the_current_folder_is_gone(self):
        with tempfile.TemporaryDirectory() as tmp, self.env(MINION_AGENTS_HOME=tmp), \
                mock.patch.object(Path, "cwd", side_effect=FileNotFoundError), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            cli.main(["where"])
        self.assertIn(tmp, out.getvalue())

    def test_relative_platform_folders_are_made_full_paths_too(self):
        for platform, var in (("linux", "XDG_DATA_HOME"), ("win32", "LOCALAPPDATA")):
            with self.subTest(platform=platform), self.env(**{var: "data"}), mock.patch.object(sys, "platform", platform):
                paths.make_absolute()
                self.assertEqual(os.environ[var], os.path.join(os.getcwd(), "data"))
                self.assertEqual(paths.db_file(), Path(os.getcwd()) / "data" / "minion-agents" / "board.db")

    def test_the_app_starts_itself_the_right_way(self):
        self.assertEqual(dispatcher.self_command(), [sys.executable, "-m", "minion_agents"])
        with mock.patch.object(sys, "frozen", True, create=True):
            self.assertEqual(dispatcher.self_command(), [sys.executable])


if __name__ == "__main__":
    unittest.main()
