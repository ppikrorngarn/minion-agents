"""minion-agents init and minion-agents doctor."""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from minion_agents import agents, cli, config, setup

PY = sys.executable


class InitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.dict(os.environ, {"MINION_AGENTS_HOME": self.tmp.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.path = Path(self.tmp.name) / "agents.json"

    def test_writes_the_template_by_default(self):
        lines = setup.init()
        self.assertEqual(json.loads(self.path.read_text()), json.loads(setup.example_text()))
        self.assertIn("minion-agents doctor", lines[1])

    def test_agent_flag_writes_just_those_agents(self):
        setup.init(["bot=bot run --fast", f"other={PY} -c {{prompt}}"])
        agents = json.loads(self.path.read_text())
        self.assertEqual(agents["bot"], {"cmd": ["bot", "run", "--fast", "{prompt}"], "reply": "stdout"})
        self.assertEqual(agents["other"]["cmd"], [PY, "-c", "{prompt}"])  # already has {prompt}, so none added
        self.assertEqual(list(agents), ["bot", "other"])

    def test_windows_paths_keep_their_backslashes(self):
        command = r'"C:\Program Files\Bot\bot.exe" --dir C:\work\repo'
        with mock.patch.object(setup.os, "name", "nt"):
            words = setup.split_command(command)
        self.assertEqual(words, [r"C:\Program Files\Bot\bot.exe", "--dir", r"C:\work\repo"])
        with mock.patch.object(setup.os, "name", "posix"):
            self.assertEqual(setup.split_command(r"bot --say a\ b"), ["bot", "--say", "a b"])  # a backslash escapes there

    @unittest.skipIf(sys.platform == "win32", "POSIX file modes")
    def test_the_file_is_private(self):
        setup.init()
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_never_overwrites_unless_forced(self):
        self.path.write_text("{}")
        with self.assertRaises(ValueError):
            setup.init()
        self.assertEqual(self.path.read_text(), "{}")
        setup.init(force=True)
        self.assertNotEqual(self.path.read_text(), "{}")

    def test_bad_agent_text(self):
        for bad in ("nocommand", "=run", "name="):
            with self.subTest(bad), self.assertRaises(ValueError):
                setup.parse_agent(bad)

    def test_the_command_line_reports_a_bad_init(self):
        self.path.write_text("{}")
        with self.assertRaises(SystemExit) as raised:
            cli.main(["init"])
        self.assertIn("already exists", str(raised.exception.code))
        with self.assertRaises(SystemExit) as raised:
            cli.main(["init", "--force", "--agent", "nocommand"])
        self.assertIn("--agent wants", str(raised.exception.code))

    def test_the_command_line(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.main(["init", "--agent", f"echoer={PY} -c pass"])
        self.assertTrue(self.path.exists())
        with contextlib.redirect_stdout(io.StringIO()) as doc, self.assertRaises(SystemExit) as raised:
            cli.main(["doctor"])
        self.assertEqual(raised.exception.code, 0, doc.getvalue())


class DoctorTest(unittest.TestCase):
    def levels(self, agents):
        return [(level, text) for level, text in setup.check_agents(agents)]

    def errors(self, agents):
        return [text for level, text in setup.check_agents(agents) if level == "error"]

    def test_a_good_agent(self):
        results = self.levels({"a": {"cmd": [PY, "-c", "{prompt}"], "cmd_edit": [PY, "{prompt}"], "parallel": 2}})
        self.assertIn(("ok", "a: read and edit, parallel 2"), results)
        self.assertFalse(self.errors({"a": {"cmd": [PY, "{prompt}"]}}))

    def test_missing_program(self):
        self.assertIn("a.cmd: cannot find the program 'no-such-program-xyz' on PATH",
                      self.errors({"a": {"cmd": ["no-such-program-xyz", "{prompt}"]}}))

    def test_unknown_and_unbalanced_placeholders(self):
        errors = self.errors({"a": {"cmd": [PY, "{promt}", "{"]}})
        self.assertTrue(any("unknown placeholder {promt}" in e for e in errors), errors)
        self.assertTrue(any("a.cmd" in e and "'{'" in e for e in errors), errors)

    def test_literal_braces_are_fine_when_doubled(self):
        self.assertFalse(self.errors({"a": {"cmd": [PY, "-c", "print({{1}})", "{prompt}"]}}))

    def test_reply_modes(self):
        base = {"cmd": [PY, "{prompt}"]}
        self.assertTrue(self.errors({"a": {**base, "reply": "yaml"}}))
        self.assertTrue(self.errors({"a": {**base, "reply": "file"}}))  # never uses {out}
        self.assertFalse(self.errors({"a": {"cmd": [PY, "{out}"], "reply": "file"}}))
        self.assertFalse(self.errors({"a": {**base, "reply": "json:result"}}))
        self.assertTrue(self.errors({"a": {**base, "reply": "json:"}}))

    def test_session_pattern(self):
        base = {"cmd": [PY, "{prompt}"]}
        self.assertTrue(self.errors({"a": {**base, "session": "no group"}}))
        self.assertTrue(self.errors({"a": {**base, "session": "(unclosed"}}))
        results = self.levels({"a": {**base, "session": "id=(\\w+)"}})
        self.assertIn("warn", [level for level, _ in results])

    def test_structure(self):
        self.assertTrue(self.errors({}))
        self.assertTrue(self.errors({"a": {}}))
        self.assertTrue(self.errors({"a": {"cmd": [PY], "cmd_edit": "not a list"}}))

    def test_the_shipped_template_parses_but_needs_real_programs(self):
        template = json.loads(setup.example_text())
        errors = self.errors(template)
        self.assertTrue(errors)
        self.assertTrue(all("cannot find the program" in e for e in errors), errors)

    def test_cwd_must_be_a_folder_name_and_a_missing_one_is_a_warning(self):
        home = {"a": {"cmd": [PY, "{prompt}"], "cwd": "~"}}
        self.assertEqual(self.errors(home), [])
        self.assertIn(("ok", "a: read only, parallel 1, starts in ~"), self.levels(home))
        for bad in ("", " ", 3, None):
            with self.subTest(cwd=bad):
                self.assertEqual(len(self.errors({"a": {"cmd": [PY, "{prompt}"], "cwd": bad}})), 1)
        for relative in ("notes", "./notes", "../notes"):  # would mean wherever the dispatcher happens to run
            with self.subTest(cwd=relative):
                found = self.errors({"a": {"cmd": [PY, "{prompt}"], "cwd": relative}})
                self.assertEqual(len(found), 1)
                self.assertIn("full path or start with ~", found[0])
        gone = os.path.join(os.path.abspath(os.sep), "no", "such", "folder", "here")  # with its drive on Windows
        missing = self.levels({"a": {"cmd": [PY, "{prompt}"], "cwd": gone}})
        self.assertIn(("warn", f"a: cwd {gone} is not a folder on this machine"), missing)

    def test_on_windows_a_full_path_names_its_drive(self):
        import ntpath
        with mock.patch.object(config, "os", mock.Mock(path=ntpath)) as fake:
            fake.name = "nt"
            self.assertTrue(config.full_path("C:\\notes"))
            for moves in ("\\notes", "/notes", "C:notes", "notes"):
                with self.subTest(cwd=moves):
                    self.assertFalse(config.full_path(moves))

    def test_needs_cwd_is_true_or_false_and_not_with_cwd(self):
        strict = {"a": {"cmd": [PY, "{prompt}"], "needs_cwd": True}}
        self.assertEqual(self.errors(strict), [])
        self.assertIn(("ok", "a: read only, parallel 1, only tasks with a folder"), self.levels(strict))
        self.assertEqual(self.errors({"a": {"cmd": [PY, "{prompt}"], "needs_cwd": False, "cwd": "~"}}), [])
        self.assertEqual(len(self.errors({"a": {"cmd": [PY, "{prompt}"], "needs_cwd": "yes"}})), 1)
        self.assertEqual(len(self.errors({"a": {"cmd": [PY, "{prompt}"], "needs_cwd": True, "cwd": "~"}})), 1)

    def test_timeout_must_be_a_positive_number(self):
        ok = {"a": {"cmd": [PY, "{prompt}"], "timeout": 1800}}
        self.assertEqual(self.errors(ok), [])
        self.assertIn(("ok", "a: read only, parallel 1, timeout 1800s"), self.levels(ok))
        for bad in ("1800", 0, -5, True, float("nan"), float("inf"), 1e19, 2_000_001):
            with self.subTest(timeout=bad):
                errors = self.errors({"a": {"cmd": [PY, "{prompt}"], "timeout": bad}})
                self.assertEqual(len(errors), 1)
                self.assertIn("timeout must be a number of seconds above 0", errors[0])

    def test_lists_are_spliced_into_commands(self):
        raw = {"$lists": {"tools": ["--allow", "Read", "Grep"]},
               "a": {"cmd": [PY, "@tools", "{prompt}"], "cmd_edit": [PY, "@tools", "--edit", "{prompt}"], "parallel": 2}}
        expanded = agents.expand(raw)
        self.assertEqual(list(expanded), ["a"])
        self.assertEqual(expanded["a"]["cmd"], [PY, "--allow", "Read", "Grep", "{prompt}"])
        self.assertEqual(expanded["a"]["cmd_edit"], [PY, "--allow", "Read", "Grep", "--edit", "{prompt}"])
        self.assertEqual(expanded["a"]["parallel"], 2)
        self.assertEqual(raw["a"]["cmd"][1], "@tools")  # the input is left alone
        self.assertEqual(self.errors(raw), [])

    def test_a_word_that_is_only_an_at_sign_is_a_word(self):
        self.assertEqual(agents.expand({"a": {"cmd": [PY, "@", "{prompt}"]}})["a"]["cmd"], [PY, "@", "{prompt}"])

    def test_doctor_names_a_missing_or_bad_list(self):
        errors = self.errors({"a": {"cmd": [PY, "@tools", "{prompt}"]}})
        self.assertEqual(errors, ["a.cmd: no list named 'tools' in $lists"])
        errors = self.errors({"$lists": {"tools": "not a list"}, "a": {"cmd": [PY, "{prompt}"]}})
        self.assertEqual(errors, ["$lists.tools must be a list of strings"])
        errors = self.errors({"$lists": {"x": ["@y"], "y": ["z"]}, "a": {"cmd": [PY, "{prompt}"]}})
        self.assertEqual(errors, ["$lists.x: a list may not use another list (@y)"])
        errors = self.errors({"$lists": {"x": ["z"]}})
        self.assertEqual(errors, ["agents.json must be an object with at least one agent"])

    def test_load_config_expands_and_refuses_a_bad_file(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        path = Path(home.name) / "agents.json"
        with mock.patch.dict(os.environ, {"MINION_AGENTS_HOME": home.name}):
            path.write_text(json.dumps({"$lists": {"t": ["--x"]}, "a": {"cmd": ["prog", "@t", "{prompt}"]}}))
            cfg = config.load_config()
            self.assertEqual(cfg.agents, {"a": {"cmd": ["prog", "--x", "{prompt}"]}})
            self.assertEqual((cfg.hooks, cfg.roots), ({}, []))
            path.write_text(json.dumps({"a": {"cmd": ["prog", "@nope", "{prompt}"]}}))
            with self.assertRaises(config.ConfigError) as stop:
                config.load_config()
            self.assertIn("no list named 'nope'", str(stop.exception))

    def test_load_config_refuses_a_missing_file_and_bad_json(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"MINION_AGENTS_HOME": tmp}):
            with self.assertRaises(config.ConfigError) as stop:
                config.load_config()
            self.assertIn("minion-agents init", str(stop.exception))
            (Path(tmp) / "agents.json").write_text("{nope")
            with self.assertRaises(config.ConfigError) as stop:
                config.load_config()
            self.assertIn("not valid JSON", str(stop.exception))

    def test_parallel_must_be_a_whole_number_of_one_or_more(self):
        self.assertFalse(self.errors({"a": {"cmd": [PY, "{prompt}"], "parallel": 2}}))
        for bad in ("2", 0, -1, True, 1.5):
            with self.subTest(parallel=bad):
                errors = self.errors({"a": {"cmd": [PY, "{prompt}"], "parallel": bad}})
                self.assertEqual(len(errors), 1, errors)
                self.assertIn("parallel must be a whole number of 1 or more", errors[0])

    def test_doctor_lists_every_bad_agent_in_one_run(self):
        raw = {"a": {"cmd": [PY, "{prompt}"], "parallel": "2"},
               "b": {"cmd": [PY, "{prompt}"], "timeout": "600"}}
        errors = self.errors(raw)
        self.assertEqual(len(errors), 2, errors)
        self.assertTrue(any(e.startswith("a: parallel must be a whole number") for e in errors), errors)
        self.assertTrue(any(e.startswith("b: timeout must be a number") for e in errors), errors)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"MINION_AGENTS_HOME": tmp}):
            (Path(tmp) / "agents.json").write_text(json.dumps(raw))
            lines, count = setup.doctor()
        self.assertEqual(count, 2)
        self.assertTrue(any("a: parallel" in line for line in lines), lines)
        self.assertTrue(any("b: timeout" in line for line in lines), lines)

    def test_doctor_reports_shape_and_machine_problems_in_one_run(self):
        raw = {"a": {"cmd": [PY, "{prompt}"], "parallel": "2"},
               "b": {"cmd": ["no-such-program-xyz", "{prompt}"]},
               "c": {"cmd": [PY, "{prompt}"]}}
        results = self.levels(raw)
        errors = [text for level, text in results if level == "error"]
        self.assertEqual(len(errors), 2, errors)
        self.assertTrue(any(e.startswith("a: parallel must be a whole number") for e in errors), errors)
        self.assertIn("b.cmd: cannot find the program 'no-such-program-xyz' on PATH", errors)
        self.assertIn(("ok", "c: read only, parallel 1"), results)  # the good agent is still confirmed
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"MINION_AGENTS_HOME": tmp}):
            (Path(tmp) / "agents.json").write_text(json.dumps(raw))
            lines, count = setup.doctor()
        self.assertEqual(count, 2)
        self.assertTrue(any("a: parallel" in line for line in lines), lines)
        self.assertTrue(any("cannot find the program" in line for line in lines), lines)

    def test_parse_joins_every_shape_problem_into_one_message(self):
        raw = {"$hooks": {"done": [PY, "{prompt}"]},
               "a": {"cmd": [PY, "{prompt}"], "parallel": "2"},
               "b": {"cmd": [PY, "{prompt}"], "reply": "yaml"}}
        self.assertEqual(len(config.problems(raw)), 3)
        with self.assertRaises(config.ConfigError) as stop:
            config.parse(raw)
        message = str(stop.exception)
        for part in ("unknown placeholder {prompt}", "a: parallel must be a whole number", "b: reply must be stdout"):
            self.assertIn(part, message)

    def test_parse_expands_the_file_once(self):
        with mock.patch.object(config, "expand", wraps=config.expand) as expanded:
            with self.assertRaises(config.ConfigError):
                config.parse({"a": {"cmd": [PY, "{prompt}"], "parallel": "2"}})
            self.assertEqual(expanded.call_count, 1)
        with mock.patch.object(config, "expand", wraps=config.expand) as expanded:
            config.parse({"a": {"cmd": [PY, "{prompt}"]}})
            self.assertEqual(expanded.call_count, 1)

    def test_usage_patterns_are_checked(self):
        base = {"cmd": [PY, "{prompt}"]}
        self.assertEqual(self.errors({"a": dict(base, usage={"cost": r"cost=([0-9.]+)"})}), [])
        for bad, expected in (("cost=x", "must be an object"), ({"cost": "cost=x"}, "needs one (group)"),
                              ({"cost": "("}, "bad pattern"), ({"cost": 3}, "must be an object")):
            with self.subTest(usage=bad):
                errors = self.errors({"a": dict(base, usage=bad)})
                self.assertEqual(len(errors), 1, errors)
                self.assertIn(expected, errors[0])

    def test_doctor_says_which_commands_take_the_prompt_on_stdin(self):
        results = setup.check_agents({"a": {"cmd": [PY, "-"], "cmd_edit": [PY, "{prompt}"]}, "b": {"cmd": [PY, "{prompt}"]}})
        self.assertIn(("ok", "a: read and edit, parallel 1, prompt on stdin for cmd"), results)
        self.assertIn(("ok", "b: read only, parallel 1"), results)

    def test_roots_are_checked(self):
        with tempfile.TemporaryDirectory() as tmp:
            results = setup.check_agents({"$roots": [tmp, "/no/such/folder"], "a": {"cmd": [PY, "{prompt}"]}})
        self.assertIn(("warn", "$roots: /no/such/folder is not a folder on this machine"), results)
        self.assertIn(("ok", f"edit tasks may point inside: {tmp}, /no/such/folder"), results)
        self.assertEqual(setup.check_agents({"$roots": "~/code", "a": {"cmd": [PY, "{prompt}"]}}),
                         [("error", "$roots must be a list of folders")])
        self.assertEqual(setup.check_agents({"$roots": ["~/code"]}),
                         [("error", "agents.json must be an object with at least one agent")])

    def test_hooks_are_checked(self):
        good = {"$hooks": {"done": [PY, "-c", "pass", "{id}", "{title}", "{agent}", "{kind}", "{text}"]},
                "a": {"cmd": [PY, "{prompt}"]}}
        self.assertEqual(self.errors(good), [])
        self.assertIn(("ok", "hooks: done"), self.levels(good))
        self.assertEqual(agents.expand(good).keys(), {"a"})  # $hooks is not an agent
        cases = {
            "unknown kind": ({"$hooks": {"started": [PY]}, "a": {"cmd": [PY, "{prompt}"]}}, "unknown; hooks are"),
            "not a list": ({"$hooks": {"done": "say hi"}, "a": {"cmd": [PY, "{prompt}"]}}, "non-empty list"),
            "bad placeholder": ({"$hooks": {"done": [PY, "{prompt}"]}, "a": {"cmd": [PY, "{prompt}"]}}, "unknown placeholder {prompt}"),
            "missing program": ({"$hooks": {"done": ["no-such-prog-xyz", "{id}"]}, "a": {"cmd": [PY, "{prompt}"]}}, "cannot find the program"),
            "not an object": ({"$hooks": ["say"], "a": {"cmd": [PY, "{prompt}"]}}, "must be an object"),
        }
        for name, (raw, expected) in cases.items():
            with self.subTest(name):
                errors = self.errors(raw)
                self.assertEqual(len(errors), 1, errors)
                self.assertIn(expected, errors[0])

    def test_doctor_machine_checks_a_good_hook_even_when_another_is_broken(self):
        raw = {"$hooks": {"done": [PY, "{prompt}"], "failed": ["no-such-program-xyz", "{id}"]},
               "a": {"cmd": [PY, "{prompt}"]}}
        errors = self.errors(raw)
        self.assertEqual(len(errors), 2, errors)
        self.assertTrue(any(e.startswith("$hooks.done:") and "unknown placeholder {prompt}" in e for e in errors), errors)
        self.assertIn("$hooks.failed: cannot find the program 'no-such-program-xyz' on PATH", errors)

    def test_doctor_reports_a_missing_file_and_bad_json(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"MINION_AGENTS_HOME": tmp}):
            lines, errors = setup.doctor()
            self.assertEqual(errors, 1)
            self.assertIn("minion-agents init", lines[0])
            (Path(tmp) / "agents.json").write_text("{nope")
            self.assertEqual(setup.doctor()[1], 1)


if __name__ == "__main__":
    unittest.main()


class DoctorWarningTest(unittest.TestCase):
    def warnings(self, agents):
        return [text for level, text in setup.check_agents(agents) if level == "warn"]

    def test_the_same_command_for_read_and_edit_is_flagged(self):
        same = [PY, "{prompt}"]
        warned = self.warnings({"a": {"cmd": same, "cmd_edit": same}})
        self.assertTrue(any("cmd and cmd_edit are the same command" in w for w in warned), warned)
        self.assertFalse(self.warnings({"a": {"cmd": same, "cmd_edit": [PY, "--write", "{prompt}"]}}))

    def test_the_same_resume_command_for_both_levels_is_flagged(self):
        resume = [PY, "{session}", "{prompt}"]
        warned = self.warnings({"a": {"cmd": [PY, "{prompt}"], "cmd_edit": [PY, "-w", "{prompt}"], "session": "id=(\\w+)",
                                      "cmd_resume": resume, "cmd_edit_resume": resume}})
        self.assertTrue(any("cmd_resume and cmd_edit_resume" in w for w in warned), warned)

    def test_a_command_started_through_env_has_its_real_program_checked(self):
        errors = [text for level, text in setup.check_agents(
            {"a": {"cmd": [PY, "{prompt}"]}, "b": {"cmd": ["env", "A=1", "no-such-program-here", "{prompt}"]}})
            if level == "error"]
        if shutil.which("env"):
            self.assertEqual(errors, ["b.cmd: cannot find the program 'no-such-program-here' on PATH"])
        else:
            self.assertEqual(errors, ["b.cmd: cannot find the program 'env' on PATH"])
        for fine in (["env", "A=1", PY, "{prompt}"], ["env", "-u", "NAME", PY, "--flag", "{prompt}"]):
            self.assertFalse([text for level, text in setup.check_agents({"a": {"cmd": fine}})
                              if level == "error" and shutil.which("env")])

    def test_the_program_env_starts_is_found_among_options_and_its_own_flags(self):
        self.assertEqual(setup._started_by_env(["A=1", "prog", "--standalone", "run"]), ["prog"])
        self.assertEqual(setup._started_by_env(["-i", "-u", "NAME", "A=1", "prog", "-x", "other"]), ["prog"])
        self.assertEqual(setup._started_by_env(["A=1"]), [])
