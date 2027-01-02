"""The dispatcher: routing, rests, failover, jobs, parallel runs, hooks, timeouts, roots and deleted tasks."""
import contextlib
import io
import json
import os
import sqlite3
import sys
import time
import unittest
from pathlib import Path
from unittest import mock
from minion_agents import agents, board, cli, config, db, dispatcher, forms, limits, loops, routing, runner, view
from tests.support import BROKEN, ECHO, LIMITED, OK, PY, Base


class StartFolderTest(Base):
    """An agent's "cwd" is where it starts when a read task names no folder."""
    WHERE = {"cmd": [PY, "-c", "import os; print(os.path.realpath(os.getcwd()))"]}

    def run_one(self, spec, **task):
        t = board.add(self.conn, "where am I", **task)
        self.dispatch({"a": spec})
        return db.get(self.conn, t)["result"]

    def test_a_read_task_with_no_folder_starts_in_the_agents(self):
        usual = os.path.realpath(self.tmp.name)
        self.assertEqual(self.run_one({**self.WHERE, "cwd": usual}), usual)

    def test_the_tasks_own_folder_wins(self):
        own = Path(self.tmp.name) / "own"
        own.mkdir()
        self.assertEqual(self.run_one({**self.WHERE, "cwd": self.tmp.name}, cwd=str(own)), os.path.realpath(own))

    def test_without_one_the_agent_starts_in_the_boards_folder(self):
        self.assertEqual(self.run_one(self.WHERE), os.path.realpath(db.board_dir(self.conn)))

    def test_it_never_applies_to_an_edit_task_and_home_is_expanded(self):
        spec, here = {"cmd": [PY], "cwd": "~/somewhere"}, "/the/board"
        self.assertEqual(dispatcher.start_folder({"cwd": None, "edit": 1}, spec, here), here)
        self.assertEqual(dispatcher.start_folder({"cwd": None, "edit": 0}, spec, here),
                         os.path.abspath(os.path.expanduser("~/somewhere")))
        self.assertEqual(dispatcher.start_folder({"cwd": "/task", "edit": 1}, spec, here), "/task")


class NeedsFolderTest(Base):
    """An agent with "needs_cwd" never starts for a task that has no folder of its own."""
    STRICT = {**OK, "needs_cwd": True}

    def test_a_task_for_anyone_skips_it_and_goes_to_the_next_agent(self):
        t = board.add(self.conn, "no folder")
        self.dispatch({"strict": self.STRICT, "easy": OK})
        self.assertEqual(db.get(self.conn, t)["claimed_by"], "easy")

    def test_with_a_folder_it_takes_the_task(self):
        t = board.add(self.conn, "has a folder", cwd=self.tmp.name)
        self.dispatch({"strict": self.STRICT, "easy": OK})
        self.assertEqual(db.get(self.conn, t)["claimed_by"], "strict")

    def test_a_task_only_it_may_take_is_blocked_with_the_reason(self):
        for task in ({"to": "strict", "strict": True}, {}):
            with self.subTest(task):
                t = board.add(self.conn, "no folder", **task)
                self.dispatch({"strict": self.STRICT})
                self.assertEqual(self.status(t), "blocked")
                self.assertIn(("dispatcher", "blocked"), self.kinds(t))
                reason = self.conn.execute("SELECT text FROM events WHERE task_id = ? AND kind = 'blocked'", (t,)).fetchone()
                self.assertIn("needs a folder", reason["text"])

    def test_add_refuses_it_in_both_front_ends_and_for_each_agent_of_a_fan_out(self):
        agents_file = Path(self.tmp.name) / "agents.json"
        agents_file.write_text(json.dumps({"strict": self.STRICT, "easy": OK}))
        with mock.patch.dict(os.environ, {"MINION_AGENTS_DB": self.db_path, "MINION_AGENTS_AGENTS": str(agents_file)}):
            for argv in (["add", "x", "--to", "strict"], ["add", "x", "--to", "easy", "--to", "strict"]):
                with self.assertRaises(SystemExit) as stop, contextlib.redirect_stderr(io.StringIO()):
                    cli.main(argv)
                self.assertIn("strict only takes a task with a folder", str(stop.exception))
            self.assertEqual(forms.add_from_answers(self.conn, {"title": "x", "to": "strict"})[0], None)
            with contextlib.redirect_stdout(io.StringIO()):
                cli.main(["add", "x", "--to", "strict", "--cwd", self.tmp.name])
                cli.main(["add", "x", "--to", "easy"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 2)


class FollowUpFolderTest(Base):
    """A follow-up's folder and agent, checked when it is added."""
    def earlier(self, agent="bot", **task):
        t = board.add(self.conn, "read it", to=agent, **task)
        self.assertTrue(board.claim(self.conn, t, agent))
        return t

    def test_an_edit_follow_up_to_a_task_with_no_folder_must_name_one(self):
        # The earlier run may have been in the agent's usual folder; the edit run would be in the board's.
        t = self.earlier()
        for level in ({"edit": True}, {"commit": True}):
            with self.subTest(level), self.assertRaises(ValueError) as refused:
                board.check_new_task(self.conn, follows=t, **level)
            self.assertIn("needs a folder", str(refused.exception))
        self.assertEqual(board.check_new_task(self.conn, follows=t, edit=True, cwd=self.tmp.name),
                         os.path.abspath(self.tmp.name))
        self.assertIsNone(board.check_new_task(self.conn, follows=t))  # a read follow-up needs none

    def test_an_edit_follow_up_inherits_the_earlier_folder(self):
        t = self.earlier(cwd=self.tmp.name)
        self.assertEqual(board.check_new_task(self.conn, follows=t, edit=True), self.tmp.name)

    def test_a_follow_up_to_an_agent_that_needs_a_folder_is_checked_without_naming_it(self):
        strict = {"bot": {**OK, "needs_cwd": True}}
        with self.assertRaises(ValueError) as refused:
            board.check_new_task(self.conn, follows=self.earlier(), agents=strict)
        self.assertIn("bot only takes a task with a folder", str(refused.exception))
        with_folder = self.earlier(cwd=self.tmp.name)
        self.assertEqual(board.check_new_task(self.conn, follows=with_folder, agents=strict), self.tmp.name)


class DispatchTest(Base):
    def test_reply_is_recorded_word_for_word(self):
        t = board.add(self.conn, "say something")
        self.dispatch({"beta": OK})
        task = db.get(self.conn, t)
        self.assertEqual((task["status"], task["claimed_by"], task["result"]), ("done", "beta", "reply from a working agent"))

    def test_out_of_tokens_reroutes_and_rests_the_agent(self):
        t = board.add(self.conn, "survive a limit")
        self.dispatch({"alpha": LIMITED, "beta": OK})
        self.assertEqual((self.status(t), db.get(self.conn, t)["claimed_by"]), ("done", "beta"))
        self.assertIn(("alpha", "limited"), self.kinds(t))
        self.assertFalse(routing.is_up(self.conn, "alpha"))
        self.assertEqual(db.get(self.conn, t)["attempts"], 0)  # a limit is not the task's fault
        # While alpha rests, new work goes straight to beta without trying alpha.
        t2 = board.add(self.conn, "next task")
        self.dispatch({"alpha": LIMITED, "beta": OK})
        self.assertEqual(self.kinds(t2), [("human", "created"), ("beta", "claimed"), ("beta", "run"), ("beta", "done")])

    def test_next_agent_sees_what_the_last_one_left(self):
        t = board.add(self.conn, "handoff")
        board.note(self.conn, t, "human", "the branch is fix/login")
        self.dispatch({"alpha": BROKEN, "beta": ECHO})
        prompt = db.get(self.conn, t)["result"]
        self.assertIn("- human (note): the branch is fix/login", prompt)
        self.assertIn("- alpha (failed): segfault in tool", prompt)

    def test_strict_task_waits_for_its_agent(self):
        t = board.add(self.conn, "needs a tool only alpha has", to="alpha", strict=True)
        self.dispatch({"alpha": LIMITED, "beta": OK})
        self.assertEqual(self.status(t), "ready")
        self.assertNotIn("beta", [agent for agent, _ in self.kinds(t)])

    def test_strict_task_blocks_after_max_attempts(self):
        t = board.add(self.conn, "always breaks", to="alpha", strict=True)
        self.dispatch({"alpha": BROKEN, "beta": OK})
        task = db.get(self.conn, t)
        self.assertEqual((task["status"], task["attempts"]), ("blocked", limits.MAX_ATTEMPTS))

    def test_task_blocks_when_every_agent_fails_then_reopens(self):
        t = board.add(self.conn, "nobody can do this")
        self.dispatch({"alpha": BROKEN, "beta": BROKEN})
        self.assertEqual(self.status(t), "blocked")
        self.assertTrue(board.reopen(self.conn, t))
        self.dispatch({"alpha": BROKEN, "beta": OK})
        self.assertEqual((self.status(t), db.get(self.conn, t)["claimed_by"]), ("done", "beta"))

    def test_all_agents_resting_leaves_task_waiting(self):
        t = board.add(self.conn, "everyone is out of tokens")
        self.dispatch({"alpha": LIMITED, "beta": LIMITED})
        self.assertEqual(self.status(t), "ready")

    def test_lane_without_a_starter_is_left_for_pulling(self):
        t = board.add(self.conn, "do this in a desktop app", to="desktop")
        self.dispatch({"beta": OK})
        self.assertEqual(self.kinds(t), [("human", "created")])
        self.assertEqual(board.claim_next(self.conn, "desktop")[0], t)

    def test_dead_agents_task_is_picked_up(self):
        t = board.add(self.conn, "claimed, then the agent vanished")
        board.claim(self.conn, t, "alpha", ttl=0.1)
        time.sleep(0.2)
        self.dispatch({"beta": OK})
        self.assertEqual((self.status(t), db.get(self.conn, t)["claimed_by"]), ("done", "beta"))

    def test_result_is_dropped_when_claim_is_lost(self):
        t = board.add(self.conn, "claim taken over while the agent runs")
        # The agent's run ends with its claim replaced by a newer one.
        retaken = {"cmd": [PY, "-c", "import sqlite3, sys; c = sqlite3.connect(sys.argv[1] + '/board.db'); "
                           "c.execute(\"UPDATE tasks SET claim_token = 'newer'\"); c.commit(); print('late reply')",
                           "{board}"]}
        said = []
        dispatcher.dispatch(self.conn, agents={"alpha": retaken}, timeout=30, say=said.append)
        self.assertIn(f"{t} result from alpha was dropped: the claim was lost", said)
        self.assertEqual(self.status(t), "running")
        self.assertIsNone(db.get(self.conn, t)["result"])

    def test_missing_program_counts_as_failure(self):
        t = board.add(self.conn, "agent not installed")
        self.dispatch({"ghost": {"cmd": ["no-such-agent-binary", "{prompt}"]}, "beta": OK})
        self.assertEqual(db.get(self.conn, t)["claimed_by"], "beta")

    def test_limit_inside_a_json_error_reply_rests_the_agent(self):
        # A CLI with JSON output reports its limit in the result field of an error reply.
        # dict() rather than {...}: commands go through str.format, so braces are placeholders.
        script = ("import json; print(json.dumps(dict(is_error=True, "
                  "result=\"You've hit your session limit \\u00b7 resets 11pm (UTC)\")))")
        limited = {"cmd": [PY, "-c", script], "reply": "json:result"}
        t = board.add(self.conn, "limit reported as JSON")
        self.dispatch({"alpha": limited, "beta": OK})
        self.assertIn(("alpha", "limited"), self.kinds(t))
        self.assertEqual(db.get(self.conn, t)["attempts"], 0)

    def test_limit_on_stdout_is_found_when_stderr_has_other_noise(self):
        # Seen with a real CLI: stderr says "Reading additional input from stdin..." while the
        # capacity error is a JSON event on stdout. Looking only at stderr counted it as a failed attempt.
        # dict() rather than {...}: commands go through str.format, so braces are placeholders.
        script = ("import sys, json; sys.stderr.write('Reading additional input from stdin...\\n'); "
                  "print(json.dumps(dict(type='turn.failed', error=dict("
                  "message='Selected model is at capacity. Please try a different model.')))); sys.exit(1)")
        t = board.add(self.conn, "capacity error on stdout")
        self.dispatch({"alpha": {"cmd": [PY, "-c", script]}, "beta": OK})
        self.assertIn(("alpha", "limited"), self.kinds(t))
        self.assertNotIn(("alpha", "failed"), self.kinds(t))
        self.assertEqual(db.get(self.conn, t)["attempts"], 0)
        self.assertFalse(routing.is_up(self.conn, "alpha"))

    def flaky_agent(self, failures, message="Selected model is at capacity. Please try a different model."):
        """An agent that prints `message` and fails the first `failures` times, then answers."""
        counter = Path(self.tmp.name) / "hits"
        script = (f"import sys, pathlib; p = pathlib.Path({str(counter)!r}); n = int(p.read_text() or 0) if p.exists() else 0; "
                  f"p.write_text(str(n + 1)); "
                  f"sys.exit({message!r}) if n < {failures} else print('answer after', n, 'busy errors')")
        return {"cmd": [PY, "-c", script]}

    def test_busy_agent_is_retried_in_the_same_pass(self):
        # The only agent that may take a strict task is at capacity once; the pass rests it briefly,
        # waits for the rest to end, and runs it again. No attempt is counted and nobody rests for long.
        t = board.add(self.conn, "strict review", to="alpha", strict=True)
        naps = []

        def nap(seconds):  # stands in for time.sleep: the rest is over when the pass looks again
            naps.append(seconds)
            routing.set_up(self.conn, "alpha")
        dispatcher.dispatch(self.conn, agents={"alpha": self.flaky_agent(1)}, timeout=30, say=lambda l: None, sleep=nap)
        self.assertEqual(self.status(t), "done")
        self.assertEqual(db.get(self.conn, t)["result"], "answer after 1 busy errors")
        self.assertEqual(db.get(self.conn, t)["attempts"], 0)
        self.assertEqual(len(naps), 1)
        self.assertLessEqual(naps[0], limits.TRANSIENT_MIN * 60 + 1)
        self.assertEqual([k for a, k in self.kinds(t) if a == "alpha"], ["claimed", "run", "limited", "claimed", "run", "done"])

    def test_busy_error_reroutes_a_task_for_anyone_and_rests_briefly(self):
        t = board.add(self.conn, "anyone may take this")
        before = db.now()
        self.dispatch({"alpha": self.flaky_agent(5), "beta": OK})
        self.assertEqual((self.status(t), db.get(self.conn, t)["claimed_by"]), ("done", "beta"))
        row = self.conn.execute("SELECT down_until, reason FROM agents WHERE name = 'alpha'").fetchone()
        self.assertLessEqual(row["down_until"] - before, limits.TRANSIENT_MIN * 60 + 5)
        self.assertEqual(row["reason"], "Selected model is at capacity. Please try a different model.")

    def test_three_busy_errors_in_a_pass_count_as_a_real_limit(self):
        t = board.add(self.conn, "always busy", to="alpha", strict=True)
        before = db.now()
        said = []
        dispatcher.dispatch(self.conn, agents={"alpha": self.flaky_agent(9)}, timeout=30, say=said.append,
                            sleep=lambda s: routing.set_up(self.conn, "alpha"))
        self.assertEqual(self.status(t), "ready")
        self.assertEqual(db.get(self.conn, t)["attempts"], 0)
        self.assertEqual(self.kinds(t).count(("alpha", "limited")), limits.TRANSIENT_HITS)
        row = self.conn.execute("SELECT down_until FROM agents WHERE name = 'alpha'").fetchone()
        self.assertGreater(row["down_until"] - before, limits.COOLDOWN_MIN * 60 - 5)
        self.assertTrue(any("waiting" in line and "run dispatch again" in line for line in said), said)

    def test_quota_error_leaves_the_task_for_the_next_pass(self):
        t = board.add(self.conn, "out of credits", to="alpha", strict=True)
        said, naps = [], []
        dispatcher.dispatch(self.conn, agents={"alpha": LIMITED}, timeout=30, say=said.append, sleep=naps.append)
        self.assertEqual(self.status(t), "ready")
        self.assertEqual(naps, [])  # half an hour is not waited on inside a pass
        self.assertTrue(any("resting until" in line and "usage limit" in line for line in said), said)
        self.assertEqual(self.conn.execute("SELECT reason FROM agents WHERE name = 'alpha'").fetchone()["reason"],
                         "You've hit your usage limit. Try again at 5pm.")

    def test_a_failure_with_no_limit_text_still_counts(self):
        script = "import sys; sys.stderr.write('noise\\n'); print('segfault in tool'); sys.exit(1)"
        t = board.add(self.conn, "plain failure")
        self.dispatch({"alpha": {"cmd": [PY, "-c", script]}, "beta": OK})
        self.assertIn(("alpha", "failed"), self.kinds(t))
        self.assertTrue(routing.is_up(self.conn, "alpha"))
        failure = [e["text"] for e in self.conn.execute("SELECT text FROM events WHERE task_id = ? AND kind = 'failed'", (t,))][0]
        self.assertEqual(failure, "noise\nsegfault in tool")

    def failing(self, script):
        """Run a task on an agent that runs `script`, and return (its task, the text of the failure)."""
        t = board.add(self.conn, "x", to="alpha")
        self.dispatch({"alpha": {"cmd": [PY, "-c", script]}, "beta": OK})
        row = self.conn.execute("SELECT text FROM events WHERE task_id = ? AND agent = 'alpha' AND kind IN "
                                "('failed', 'limited')", (t,)).fetchone()
        return t, row["text"]

    def test_work_that_talks_about_limits_does_not_rest_the_agent(self):
        t, _ = self.failing("import sys; print('the quota check is at login.py:429\\none\\ntwo\\nthree'); "
                            "sys.exit('segfault in tool')")
        self.assertIn(("alpha", "failed"), self.kinds(t))
        self.assertTrue(routing.is_up(self.conn, "alpha"))

    def test_a_killed_run_is_never_a_limit(self):
        t, _ = self.failing("import sys; print('looking at the rate limit code'); sys.exit(143)")  # as a shell says it
        self.assertIn(("alpha", "failed"), self.kinds(t))
        self.assertEqual(limits.limit_text("usage limit", "", -15), "")  # as Python says it
        self.assertTrue(routing.is_up(self.conn, "alpha"))

    def test_one_long_line_of_json_is_mostly_work(self):
        work = '{"type": "item", "out": "the quota check in billing.py ' + "x" * 3000 + '"}'
        self.assertIsNone(limits.classify(limits.limit_text("", work + '\n{"type": "failed", "error": "segfault"}', 1)))

    def test_a_limit_above_a_stack_trace_or_closing_brackets_still_counts(self):
        trace = "Error: 429 quota exceeded\n" + "".join(f"    at step{n} (/app/main.js:{n}:7)\n" for n in range(8))
        nested = '{\n  "error": {\n    "message": "Quota exceeded",\n    "details": []\n  }\n}\n'
        for text in (trace, nested, "at capacity"):
            with self.subTest(text[:20]):
                self.assertIsNotNone(limits.classify(limits.limit_text(text, "", 1)))

    def test_a_system_too_busy_to_start_the_agent_is_not_the_tasks_fault(self):
        t = board.add(self.conn, "x", to="alpha")
        with mock.patch("subprocess.Popen", side_effect=BlockingIOError(35, "Resource temporarily unavailable")), \
                mock.patch.object(dispatcher, "TRANSIENT_HITS", 1):
            self.dispatch({"alpha": OK})
        self.assertIn(("alpha", "limited"), self.kinds(t))
        self.assertNotIn(("alpha", "failed"), self.kinds(t))

    def test_a_long_reply_does_not_hide_the_error(self):
        t, text = self.failing("import sys; print('word ' * 2000); sys.exit('HTTP 401: Invalid API key.')")
        self.assertIn("HTTP 401: Invalid API key.", text)
        self.assertIn("word word", text)
        self.assertLessEqual(len(text), 2001)
        self.assertIn(("alpha", "limited"), self.kinds(t))
        self.assertEqual(routing.agent_row(self.conn, "alpha")["reason"], "HTTP 401: Invalid API key.")

    def test_blocked_event_and_hook_skip_a_task_claimed_by_hand(self):
        # The block UPDATE is guarded by CLAIMABLE. A person takes the task between the pass looking
        # at it and the write, so no row changes: it stays running, with no blocked event, line or hook.
        t = board.add(self.conn, "claimed in between", to="alpha", strict=True)
        hook_path = Path(self.tmp.name) / "blocked.log"
        hook = [PY, "-c", "import sys; open(sys.argv[1], 'a').write('fired')", str(hook_path)]
        real, said = dispatcher.pick_agent, []

        def pick(conn, task, agents, busy=()):
            agent, why = real(conn, task, agents, busy)
            if agent is None and why and why.startswith("blocked"):
                board.claim(conn, task["id"], "human", steal=True)  # taken by hand just before the block
            return agent, why

        with mock.patch("minion_agents.dispatcher.pick_agent", pick):
            dispatcher.dispatch(self.conn, agents={"alpha": BROKEN}, timeout=30, say=said.append,
                                hooks={"blocked": hook})
        self.assertEqual((self.status(t), db.get(self.conn, t)["claimed_by"]), ("running", "human"))
        self.assertNotIn(("dispatcher", "blocked"), self.kinds(t))
        self.assertFalse(hook_path.exists())
        self.assertFalse(any("blocked" in line for line in said), said)


    def test_a_null_run_time_is_the_default(self):
        t = board.add(self.conn, "x")
        dispatcher.dispatch(self.conn, agents={"alpha": {**OK, "timeout": None}}, timeout=30, say=lambda line: None)
        self.assertEqual(self.status(t), "done")

    def test_the_longest_run_time_works(self):
        t = board.add(self.conn, "x")
        dispatcher.dispatch(self.conn, agents={"alpha": OK}, timeout=limits.MAX_RUN_SECONDS, say=lambda line: None)
        self.assertEqual(self.status(t), "done")

    def test_a_dry_run_blocks_nothing_and_runs_no_hook(self):
        hook_path = Path(self.tmp.name) / "blocked.log"
        hook = [PY, "-c", "import sys; open(sys.argv[1], 'a').write('fired')", str(hook_path)]
        t = board.add(self.conn, "fix the code", edit=True, cwd=self.tmp.name)
        free = board.add(self.conn, "look at the code")
        said = []
        dispatcher.dispatch(self.conn, agents={"alpha": OK}, timeout=30, say=said.append, hooks={"blocked": hook},
                            dry_run=True)
        self.assertEqual(said, [f"{t} would be blocked: no agent that may take this has a command for edit tasks",
                                f"{free} would go to alpha"])
        self.assertEqual((self.status(t), self.status(free)), ("ready", "ready"))
        self.assertEqual(self.kinds(t), [("human", "created")])
        self.assertFalse(hook_path.exists())
        self.assertIsNotNone(board.claim(self.conn, t, "human"))  # its approval is still there


class LoopsTest(Base):
    """Several `dispatch --loop`, each with its own agents, on one board."""

    def setUp(self):
        super().setUp()
        self.edit = {"cmd": OK["cmd"], "cmd_edit": OK["cmd"]}
        self.loops = {}

    def loop(self, name, agents, settled=True, **kw):
        loop = self.loops.setdefault(name, loops.Loop(self.conn, name))
        loop.since = db.now() - (loops.GRACE + 1 if settled else 1)
        dispatcher.dispatch(self.conn, agents=agents, timeout=30, say=lambda line: None, loop=loop, **kw)

    def add_edit(self, **kw):
        return board.add(self.conn, "edit", edit=True, cwd=self.tmp.name, **kw)

    def holder(self, t):
        return db.get(self.conn, t)["claimed_by"] if self.status(t) == "done" else self.status(t)

    def test_a_task_another_loop_may_take_is_not_blocked(self):
        self.loop("two", {"beta": self.edit})  # says what it can start
        edit = self.add_edit()
        self.loop("one", {"alpha": OK})
        self.assertEqual(self.status(edit), "ready")
        self.loop("two", {"beta": self.edit})
        self.assertEqual(self.holder(edit), "beta")

    def test_a_failed_task_goes_on_to_the_other_loop_and_is_blocked_when_all_failed(self):
        self.loop("two", {"beta": BROKEN})
        t = board.add(self.conn, "x")
        self.loop("one", {"alpha": BROKEN})
        self.assertEqual(self.status(t), "ready")
        self.loop("two", {"beta": BROKEN})
        self.assertEqual(self.status(t), "blocked")
        self.assertEqual([a for a, kind in self.kinds(t) if kind == "failed"], ["alpha", "beta"])

    def test_a_task_that_names_its_agent_never_goes_to_another_loop(self):
        self.loop("two", {"beta": self.edit})
        failed = board.add(self.conn, "x", to="alpha")
        unable = self.add_edit(to="alpha")
        self.loop("one", {"alpha": BROKEN}, settled=False)  # failed it, and blocks nothing yet
        self.loop("two", {"beta": self.edit})
        self.assertEqual((self.status(failed), self.status(unable)), ("ready", "ready"))
        self.loop("one", {"alpha": BROKEN})
        self.assertEqual((self.status(failed), self.status(unable)), ("blocked", "blocked"))
        self.assertNotIn("beta", [a for t in (failed, unable) for a, _ in self.kinds(t)])

    def test_a_task_for_an_agent_of_another_loop_waits_for_it(self):
        t = board.add(self.conn, "x", to="alpha")
        self.loop("two", {"beta": OK})
        self.assertEqual(self.status(t), "ready")
        routing.set_down(self.conn, "alpha", 30)
        strict = board.add(self.conn, "y", to="alpha", strict=True)
        self.loop("two", {"beta": OK})
        self.assertEqual((self.status(t), self.status(strict)), ("ready", "ready"))

    def test_two_loops_may_have_an_agent_of_one_name(self):
        for strict in (False, True):
            self.loop("two", {"alpha": self.edit})
            self.loop("three", {"alpha": OK})
            t = self.add_edit(to="alpha", strict=strict)
            self.loop("one", {"alpha": OK})
            self.assertEqual(self.status(t), "ready")
            self.loop("two", {"alpha": self.edit})
            self.assertEqual(self.holder(t), "alpha")

    def test_a_task_for_a_resting_agent_of_a_loop_that_says_nothing_is_not_blocked(self):
        routing.set_down(self.conn, "beta", 30)
        t = self.add_edit(to="beta")
        self.loop("one", {"alpha": OK})
        self.loop("one", {"alpha": {"cmd": OK["cmd"], "cmd_edit": BROKEN["cmd"]}})
        self.assertEqual(self.status(t), "ready")

    def test_a_follow_up_waits_for_the_loop_of_the_agent_that_ran_the_first_task(self):
        first = board.add(self.conn, "first")
        second = board.add(self.conn, "then", follows=first, after=[first], hold=True)
        self.loop("one", {"alpha": OK})
        board.approve(self.conn, second)
        self.loop("two", {"beta": OK})
        self.assertEqual(self.status(second), "ready")
        self.loop("one", {"alpha": OK})
        self.assertEqual(self.holder(second), "alpha")

    def test_a_new_loop_blocks_nothing_yet_and_one_that_stopped_is_counted_on_a_little_longer(self):
        t = self.add_edit()
        self.loop("one", {"alpha": OK}, settled=False)
        self.assertEqual(self.status(t), "ready")
        self.loop("two", {"alpha": OK})  # no better
        self.assertEqual(self.status(t), "blocked")
        loop = loops.Loop(self.conn, "x")
        loop.since -= 1000
        self.assertTrue(loop.settled())
        loop.seen -= loops.GRACE + 1  # the computer slept
        self.assertFalse(loop.settled())
        loop.since, loop.seen = db.now() + 3000, db.now() + 3600  # the clock was set back
        self.assertFalse(loop.settled())
        self.assertLessEqual(loop.since, db.now())

    def test_a_strict_task_and_one_outside_every_root_are_still_blocked(self):
        self.loop("two", {"beta": self.edit}, roots=["/nowhere"])
        strict = board.add(self.conn, "x", to="alpha", strict=True)
        outside = self.add_edit()
        self.loop("one", {"alpha": BROKEN})
        self.assertEqual((self.status(strict), self.status(outside)), ("blocked", "blocked"))

    def test_a_loop_that_is_gone_is_not_waited_for(self):
        self.loop("two", {"beta": self.edit})
        self.conn.execute("UPDATE loops SET until = ?", (db.now() - 1,))
        t = self.add_edit()
        self.loop("one", {"alpha": OK})
        self.assertEqual(self.status(t), "blocked")
        self.assertEqual([r["id"] for r in self.conn.execute("SELECT id FROM loops")], ["one"])

    def test_a_row_that_makes_no_sense_is_skipped(self):
        able = '{"beta": {"cmd_edit": true, "needs_cwd": false, "roots": %s}}'
        rows = [(text, db.now() + 60) for text in ("nonsense", "[]", '{"beta": 1}', '{"beta": {}}', "[" * 200000,
                                                   able % '["~nosuchuser/x"]', able % '["a\\u0000b"]')]
        rows += [(able % "[]", "zzz"), (able % "[]", db.now() + 1e9)]  # would never run out
        for i, (text, until) in enumerate(rows):
            self.conn.execute("INSERT INTO loops VALUES (?, ?, ?)", (f"bad{i}", text, until))
        self.conn.execute("INSERT INTO loops VALUES ('bytes', CAST(x'ff' AS TEXT), ?)", (db.now() + 60,))
        t = self.add_edit()
        self.loop("one", {"alpha": OK})
        self.assertEqual(self.status(t), "blocked")
        self.assertFalse(self.conn.execute("SELECT 1 FROM loops WHERE id IN ('bad7', 'bad8')").fetchone())

    def test_the_command_goes_on_saying_so_while_it_loops(self):
        seen = []

        def nap(seconds):
            self.conn.execute("DELETE FROM loops")
            end = time.monotonic() + 10
            while not seen and time.monotonic() < end:  # the pass is over, and the loop says it again all the same
                seen.extend(r["agents"] for r in self.conn.execute("SELECT agents FROM loops"))
            raise SystemExit(0)
        path = Path(self.tmp.name) / "agents.json"
        path.write_text(json.dumps({"alpha": OK}))
        with mock.patch.dict(os.environ, {"MINION_AGENTS_DB": self.db_path, "MINION_AGENTS_AGENTS": str(path)}), \
                mock.patch.object(loops, "SAY_EVERY", 0.05), \
                mock.patch.object(cli.signal, "signal"), mock.patch.object(cli.time, "sleep", nap):
            with self.assertRaises(SystemExit):
                cli.main(["dispatch", "--loop", "5"])
            self.assertEqual([list(json.loads(text)) for text in seen], [["alpha"]])
            self.conn.execute("DELETE FROM loops")
            cli.main(["dispatch"])
        self.assertFalse(self.conn.execute("SELECT 1 FROM loops").fetchone())


class LimitTextTest(unittest.TestCase):
    """LIMIT_RE against text real agent CLIs print. Product names and URLs are replaced."""

    # Usage limits, credits and expired logins: the agent should rest.
    RESTING = [
        "You've hit your usage limit. Upgrade to Pro (https://example.com/pro), visit "
        "https://example.com/usage to purchase more credits or try again at 1:26 AM.",
        "You're out of credits. Your workspace is out of credits. Add credits to continue.",
        "Usage limit reached. You've reached your usage limit. Increase your limits to continue.",
        "Quota exceeded. Check your plan and billing details.",
        "Selected model is at capacity. Please try a different model.",
        "Your access token could not be refreshed because your refresh token has expired. "
        "Please log out and sign in again.",
        "no credentials were found. Run agent login or provide an API key through a supported auth env var.",
        "You've hit your session limit \u00b7 resets 11pm (UTC)",
        "You've hit your weekly limit \u00b7 resets Oct 9, 5pm (UTC)",
        "You've hit your team's shared budget. Switch to another model to continue this chat.",
        "You're out of usage credits. /model to switch models.",
        "You're out of extra usage",
        "Credit balance is too low",
        "Failed to authenticate: OAuth session expired and could not be refreshed",
        "Failed to authenticate. API Error: 401 OAuth access token has expired. Re-authenticate to continue.",
        "Not logged in \u00b7 Run /login",
        "API call failed after 3 retries: HTTP 429: Service capacity or quota was reached. "
        "Slow down and retry shortly.",
        "API call failed after 3 retries: HTTP 429: Your token-plan 1-week quota has been exhausted.",
        "Billing or credits exhausted: HTTP 402: Insufficient available credits for this inference request.",
        "HTTP 401: Your API key is invalid, blocked or out of funds.",
        "HTTP 401: Invalid API key.",
        "Error: Provider request failed with HTTP 401 (POST https://example.com/v1/messages)",
    ]

    # Ordinary failures: these count against the task.
    FAILING = [
        "segfault in tool",
        "timed out after 600s",
        "exit code 1",
        "API call failed after 3 retries: Connection error.",
        "Could not start command 'agent'. Install the CLI or set its path.",
        "agent -z: no final response was produced; treating the run as failed.",
        "Traceback (most recent call last):\n  File \"main.py\", line 3\nSyntaxError: invalid syntax",
        "fatal: not a git repository (or any of the parent directories): .git",
        "error: unknown option '--fast'",
        "Error: ENOENT: no such file or directory, open 'login.py'",
        "tests failed: 2 of 30, see test_session.py",
    ]

    # Busy, not empty: the agent rests a couple of minutes and the pass comes back to it.
    TRANSIENT = [
        "Selected model is at capacity. Please try a different model.",
        "API call failed after 3 retries: HTTP 429: Service capacity or quota was reached. "
        "Slow down and retry shortly.",
        "API Error: 529 Overloaded",
        "The service is temporarily unavailable. Please try again later.",
    ]

    def test_limit_and_login_messages_match(self):
        for text in self.RESTING:
            with self.subTest(text=text):
                self.assertRegex(text, limits.LIMIT_RE)
                self.assertIn(limits.classify(text), ("limited", "transient"))

    def test_ordinary_failures_do_not_match(self):
        for text in self.FAILING:
            with self.subTest(text=text):
                self.assertNotRegex(text, limits.LIMIT_RE)
                self.assertIsNone(limits.classify(text))

    def test_busy_errors_are_transient(self):
        for text in self.TRANSIENT:
            with self.subTest(text=text):
                self.assertEqual(limits.classify(text), "transient")

    def test_quota_and_login_errors_are_not_transient(self):
        hard = [t for t in self.RESTING if t not in self.TRANSIENT]
        self.assertTrue(hard)
        for text in hard:
            with self.subTest(text=text):
                self.assertEqual(limits.classify(text), "limited")

    def test_reason_is_the_matching_line(self):
        text = "Reading additional input from stdin...\n" + "diff --git a/x b/x\n" * 50 + \
               '{"type":"turn.failed","error":{"message":"Selected model is at capacity."}}'
        self.assertEqual(limits.limit_reason(text), '{"type":"turn.failed","error":{"message":"Selected model is at capacity."}}')
        self.assertEqual(limits.limit_reason("x" * 500 + " quota"), ("x" * 500 + " quota")[:200])


class EditLevelTest(Base):
    READER = {"cmd": [PY, "-c", "print('ran the read command')"]}
    EDITOR = {"cmd": [PY, "-c", "print('ran the read command')"],
              "cmd_edit": [PY, "-c", "print('ran the edit command')"]}

    def result(self, task_id):
        task = db.get(self.conn, task_id)
        return task["status"], task["claimed_by"], task["result"]

    def test_task_is_read_only_unless_added_with_edit(self):
        read = board.add(self.conn, "look at the code")
        edit = board.add(self.conn, "fix the code", edit=True)
        self.dispatch({"alpha": self.EDITOR})
        self.assertEqual(self.result(read), ("done", "alpha", "ran the read command"))
        self.assertEqual(self.result(edit), ("done", "alpha", "ran the edit command"))

    def test_edit_task_skips_agents_without_an_edit_command(self):
        t = board.add(self.conn, "fix the code", to="alpha", edit=True)
        self.dispatch({"alpha": self.READER, "beta": self.EDITOR})
        self.assertEqual(self.result(t), ("done", "beta", "ran the edit command"))
        self.assertNotIn("alpha", [agent for agent, _ in self.kinds(t)])

    def test_edit_task_blocks_when_nobody_may_edit(self):
        t = board.add(self.conn, "fix the code", edit=True)
        strict = board.add(self.conn, "fix it, alpha only", to="alpha", strict=True, edit=True)
        self.dispatch({"alpha": self.READER, "beta": self.READER})
        for task_id in (t, strict):
            self.assertEqual(self.status(task_id), "blocked")
            reason = self.conn.execute("SELECT text FROM events WHERE task_id = ? AND kind = 'blocked'", (task_id,)).fetchone()
            self.assertIn("edit", reason["text"])

    def test_prompt_states_the_level_and_placeholders_are_filled(self):
        folder = Path(self.tmp.name)
        show = {"cmd": [PY, "-c", "import sys; print(sys.argv[1]); print('board=' + sys.argv[2])", "{prompt}", "{board}"]}
        show["cmd_edit"] = show["cmd"]
        read = board.add(self.conn, "look")
        edit = board.add(self.conn, "change", edit=True, cwd=str(folder))
        self.dispatch({"alpha": show})
        self.assertIn("This task is read-only.", db.get(self.conn, read)["result"])
        self.assertIn(f"You may change files inside {folder}.", db.get(self.conn, edit)["result"])
        board_arg = db.get(self.conn, edit)["result"].rsplit("board=", 1)[1]
        self.assertEqual(Path(board_arg).resolve(), folder.resolve())  # Windows may name it by its 8.3 short path

    def test_board_made_before_edit_levels_still_opens(self):
        old_path = str(Path(self.tmp.name) / "old.db")
        old = db.connect(old_path)
        old.execute("ALTER TABLE tasks DROP COLUMN edit")
        old.execute("PRAGMA user_version = 0")  # a board made before --edit predates schema versions
        old.close()
        conn = db.connect(old_path)
        self.addCleanup(conn.close)
        t = board.add(conn, "added after the upgrade")
        self.assertEqual(db.get(conn, t)["edit"], 0)


def meets(me, other):
    """An agent that marks it started, then waits for `other` to start too. Fails if run alone."""
    code = ("import os, sys, time; d = sys.argv[1]; open(os.path.join(d, sys.argv[2]), 'w').close(); "
            "end = time.time() + 3\n"
            "while not os.path.exists(os.path.join(d, sys.argv[3])):\n"
            "    time.sleep(0.02)\n"
            "    if time.time() > end: sys.exit('ran alone')\n"
            "print('met ' + sys.argv[3])")
    return {"cmd": [PY, "-c", code, "{board}", me, other]}


def solo(name):
    """Holds a lock file named after the agent for a moment; a second run of it at the same time fails."""
    code = ("import os, sys, time; p = os.path.join(sys.argv[1], sys.argv[2] + '.lock')\n"
            "try: fd = os.open(p, os.O_CREAT | os.O_EXCL)\n"
            "except FileExistsError: sys.exit('two runs at once')\n"
            "time.sleep(0.3); os.close(fd); os.remove(p); print('ran alone')")
    return {"cmd": [PY, "-c", code, "{board}", name]}


class JobsTest(Base):
    def run_jobs(self, agents, jobs):
        said = []
        dispatcher.dispatch(self.conn, agents=agents, timeout=30, say=said.append, jobs=jobs)
        return said

    def test_two_agents_run_at_the_same_time(self):
        a = board.add(self.conn, "first", to="alpha")
        b = board.add(self.conn, "second", to="beta")
        self.run_jobs({"alpha": meets("a", "b"), "beta": meets("b", "a")}, jobs=2)
        self.assertEqual(db.get(self.conn, a)["result"], "met b")
        self.assertEqual(db.get(self.conn, b)["result"], "met a")

    def test_one_job_still_runs_one_at_a_time(self):
        a = board.add(self.conn, "first", to="alpha")
        board.add(self.conn, "second", to="beta")
        # alpha waits for beta, which cannot start until alpha ends, so alpha fails and beta takes it.
        agents = {"alpha": meets("a", "b"), "beta": OK}
        start = time.time()
        self.run_jobs(agents, jobs=1)
        self.assertIn(("alpha", "failed"), self.kinds(a))
        self.assertGreater(time.time() - start, 2.5)

    def test_same_agent_never_runs_twice_at_once(self):
        ids = [board.add(self.conn, f"task {i}") for i in range(3)]
        self.run_jobs({"alpha": solo("alpha")}, jobs=3)
        for t in ids:
            self.assertEqual((self.status(t), db.get(self.conn, t)["result"]), ("done", "ran alone"))

    def test_task_for_a_busy_agent_waits_instead_of_rerouting(self):
        first = board.add(self.conn, "for anyone")
        second = board.add(self.conn, "for alpha", to="alpha")
        self.run_jobs({"alpha": solo("alpha"), "beta": OK}, jobs=2)
        self.assertEqual(db.get(self.conn, first)["claimed_by"], "alpha")
        self.assertEqual(db.get(self.conn, second)["claimed_by"], "alpha")
        self.assertNotIn("beta", [agent for agent, _ in self.kinds(second)])

    def test_task_for_anyone_goes_to_a_free_agent(self):
        ids = [board.add(self.conn, f"task {i}") for i in range(2)]
        self.run_jobs({"alpha": solo("alpha"), "beta": solo("beta")}, jobs=2)
        self.assertEqual({db.get(self.conn, t)["claimed_by"] for t in ids}, {"alpha", "beta"})

    def test_limits_and_failures_still_reroute_with_jobs(self):
        limited = board.add(self.conn, "survive a limit", to="alpha")
        broken = board.add(self.conn, "survive a crash", to="gamma")
        # alpha rests and gamma fails, so both tasks end with beta.
        self.run_jobs({"alpha": LIMITED, "beta": OK, "gamma": BROKEN}, jobs=3)
        for t in (limited, broken):
            self.assertEqual((self.status(t), db.get(self.conn, t)["claimed_by"]), ("done", "beta"))
            # A limit never counts as an attempt; each failure counts once. Which free agent
            # takes the limited task first depends on timing, so count failures instead of assuming.
            failures = sum(kind == "failed" for _, kind in self.kinds(t))
            self.assertEqual(db.get(self.conn, t)["attempts"], failures)
        self.assertFalse(routing.is_up(self.conn, "alpha"))
        self.assertIn(("alpha", "limited"), self.kinds(limited))
        self.assertIn(("gamma", "failed"), self.kinds(broken))

    def test_strict_task_blocks_after_max_attempts_with_jobs(self):
        t = board.add(self.conn, "always breaks", to="alpha", strict=True)
        other = board.add(self.conn, "fine")
        self.run_jobs({"alpha": BROKEN, "beta": OK}, jobs=2)
        self.assertEqual((self.status(t), db.get(self.conn, t)["attempts"]), ("blocked", limits.MAX_ATTEMPTS))
        self.assertEqual(self.status(other), "done")

    def test_lost_claim_is_still_dropped_with_jobs(self):
        t = board.add(self.conn, "claim taken over while the agent runs")
        retaken = {"cmd": [PY, "-c", "import sqlite3, sys; c = sqlite3.connect(sys.argv[1] + '/board.db'); "
                           "c.execute(\"UPDATE tasks SET claim_token = 'newer'\"); c.commit(); print('late reply')",
                           "{board}"]}
        said = self.run_jobs({"alpha": retaken, "beta": OK}, jobs=2)
        self.assertIn(f"{t} result from alpha was dropped: the claim was lost", said)
        self.assertIsNone(db.get(self.conn, t)["result"])

    def test_a_locked_board_does_not_drop_the_other_runs_results(self):
        # One run's board write hits a locked file (sqlite3.OperationalError). The pass says so and
        # carries on: the other run's result is still recorded, and the locked task keeps its claim.
        a = board.add(self.conn, "write fails", to="alpha")
        b = board.add(self.conn, "write succeeds", to="beta")
        real_done = dispatcher.done

        def done(conn, task_id, agent, result, token=None):
            if task_id == a:
                raise sqlite3.OperationalError("database is locked")
            return real_done(conn, task_id, agent, result, token)

        with mock.patch("minion_agents.dispatcher.done", done):
            said = self.run_jobs({"alpha": OK, "beta": OK}, jobs=2)
        self.assertEqual((self.status(b), db.get(self.conn, b)["result"]), ("done", "reply from a working agent"))
        self.assertEqual(self.status(a), "running")
        self.assertTrue(any("board write failed" in line for line in said), said)

    def test_jobs_below_one_is_refused(self):
        with mock.patch.dict(os.environ, {"MINION_AGENTS_DB": self.db_path}), self.assertRaises(SystemExit), \
                contextlib.redirect_stderr(io.StringIO()):
            cli.main(["dispatch", "--jobs", "0"])

    def test_loop_must_be_a_number_of_seconds_above_0(self):
        for loop in ("0", "-5", "nan", "inf", "1e12"):
            err = io.StringIO()
            with self.subTest(loop=loop), mock.patch.dict(os.environ, {"MINION_AGENTS_DB": self.db_path}), \
                    self.assertRaises(SystemExit) as stop, contextlib.redirect_stderr(err):
                cli.main(["dispatch", "--loop", loop])
            self.assertEqual(stop.exception.code, 2)
            self.assertIn("--loop must be", err.getvalue())


class HooksTest(Base):
    """$hooks in agents.json: a command per outcome, run after the board is written."""

    def hook(self, kind):
        """A hook that appends 'kind id agent text' to a file. Returns (command, path)."""
        path = Path(self.tmp.name) / f"{kind}.log"
        code = "import sys; open(sys.argv[1], 'a').write(' | '.join(sys.argv[2:]) + chr(10))"
        return [PY, "-c", code, str(path), "{kind}", "{id}", "{agent}", "{title}", "{text}"], path

    def go(self, agents, hooks):
        dispatcher.dispatch(self.conn, agents=agents, timeout=30, say=lambda l: None, hooks=hooks)

    def test_done_hook_gets_the_fields(self):
        cmd, path = self.hook("done")
        t = board.add(self.conn, "finish me", to="alpha")
        self.go({"alpha": OK}, {"done": cmd})
        self.assertEqual(path.read_text(), f"done | {t} | alpha | finish me | reply from a working agent\n")
        self.assertNotIn(("dispatcher", "hook"), self.kinds(t))

    def test_limited_failed_and_blocked_hooks(self):
        limited, lpath = self.hook("limited")
        failed, fpath = self.hook("failed")
        blocked, bpath = self.hook("blocked")
        hooks = {"limited": limited, "failed": failed, "blocked": blocked}
        t = board.add(self.conn, "hard one")
        self.go({"alpha": LIMITED, "beta": OK}, hooks)
        self.assertEqual(lpath.read_text(), f"limited | {t} | alpha | hard one | You've hit your usage limit. Try again at 5pm.\n")
        t2 = board.add(self.conn, "doomed", to="beta")
        self.go({"beta": BROKEN}, hooks)  # the only agent fails it: nobody is left
        self.assertEqual(fpath.read_text(), f"failed | {t2} | beta | doomed | segfault in tool\n")
        self.assertEqual(bpath.read_text(), f"blocked | {t2} | beta | doomed | every agent that could take this has failed it\n")
        self.assertEqual(self.status(t2), "blocked")

    def test_a_failing_hook_is_noted_and_the_task_is_still_done(self):
        t = board.add(self.conn, "x", to="alpha")
        self.go({"alpha": OK}, {"done": [PY, "-c", "import sys; sys.exit('hook broke')"]})
        self.assertEqual(self.status(t), "done")
        note = [e["text"] for e in self.conn.execute("SELECT text FROM events WHERE task_id = ? AND kind = 'hook'", (t,))]
        self.assertEqual(note, ["done hook: exit code 1: hook broke"])
        t2 = board.add(self.conn, "y", to="alpha")
        self.go({"alpha": OK}, {"done": ["/no/such/program", "{id}"]})
        self.assertEqual(self.status(t2), "done")
        self.assertTrue(any("done hook" in e["text"] for e in self.conn.execute("SELECT text FROM events WHERE task_id = ?", (t2,))))

    def test_no_hooks_by_default_when_agents_are_given(self):
        t = board.add(self.conn, "x", to="alpha")
        self.dispatch({"alpha": OK})
        self.assertEqual(self.kinds(t), [("human", "created"), ("alpha", "claimed"), ("alpha", "run"), ("alpha", "done")])

    def test_hooks_come_from_agents_json_with_lists(self):
        cmd, path = self.hook("done")
        home = Path(self.tmp.name) / "home"; home.mkdir()
        (home / "agents.json").write_text(json.dumps({
            "$lists": {"fields": cmd[4:]}, "$hooks": {"done": cmd[:4] + ["@fields"]}, "alpha": OK}))
        with mock.patch.dict(os.environ, {"MINION_AGENTS_HOME": str(home)}):
            self.assertEqual(config.load_config().hooks, {"done": cmd})
            t = board.add(self.conn, "from file", to="alpha")
            dispatcher.dispatch(self.conn, timeout=30, say=lambda l: None)
        self.assertTrue(path.read_text().startswith(f"done | {t} | alpha | from file"))


class TimeoutTest(Base):
    SLOW = {"cmd": [PY, "-c", "import time; time.sleep(3); print('slow but fine')"]}

    def test_agent_timeout_replaces_the_default(self):
        t = board.add(self.conn, "slow agent", to="slow", strict=True)
        dispatcher.dispatch(self.conn, agents={"slow": {**self.SLOW, "timeout": 10}}, timeout=1, say=lambda l: None)
        self.assertEqual((self.status(t), db.get(self.conn, t)["result"]), ("done", "slow but fine"))
        claimed = next(e for e in self.conn.execute("SELECT text FROM events WHERE task_id = ? AND kind = 'claimed'", (t,)))
        self.assertEqual(claimed["text"], "for 70s")  # the claim lasts a minute longer than the agent's timeout

    def test_default_applies_without_an_agent_timeout(self):
        t = board.add(self.conn, "slow agent", to="slow", strict=True)
        dispatcher.dispatch(self.conn, agents={"slow": self.SLOW}, timeout=1, say=lambda l: None)
        failed = [e["text"] for e in self.conn.execute("SELECT text FROM events WHERE task_id = ? AND kind = 'failed'", (t,))]
        self.assertEqual(failed[0], "timed out after 1s")

    def test_other_agents_keep_the_default(self):
        t = board.add(self.conn, "quick agent", to="quick", strict=True)
        dispatcher.dispatch(self.conn, agents={"slow": {**self.SLOW, "timeout": 10}, "quick": OK}, timeout=5,
                            say=lambda l: None)
        claimed = next(e for e in self.conn.execute("SELECT text FROM events WHERE task_id = ? AND kind = 'claimed'", (t,)))
        self.assertEqual(claimed["text"], "for 65s")

    @unittest.skipIf(sys.platform == "win32", "process groups are checked the POSIX way")
    def test_the_agent_runs_in_its_own_process_group(self):
        agent = {"cmd": [PY, "-c", "import os; print('own group' if os.getpgrp() == os.getpid() else 'shared group')"]}
        t = board.add(self.conn, "grouped", to="alpha")
        self.dispatch({"alpha": agent})
        self.assertEqual(db.get(self.conn, t)["result"], "own group")

    @unittest.skipIf(sys.platform == "win32", "os.killpg is POSIX")
    def test_timeout_stops_the_processes_the_agent_started(self):
        # The agent starts a child that keeps writing to a file, then runs out of time itself.
        # The child must stop too: the task goes to another agent, working in the same folder.
        # Its output goes to DEVNULL, so the file's growth is the only sign it is still working.
        mark = Path(self.tmp.name) / "child.log"
        child = "import sys, time\nfor _ in range(50):\n    open(sys.argv[1], 'a').write('tick\\n')\n    time.sleep(0.1)"
        parent = ("import os, subprocess, sys, time\n"
                  "subprocess.Popen([sys.executable, '-c', sys.argv[2], sys.argv[1]], "
                  "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
                  "end = time.time() + 1.5\n"
                  "while not os.path.exists(sys.argv[1]) and time.time() < end: time.sleep(0.02)\n"
                  "time.sleep(5)")
        agent = {"cmd": [PY, "-c", parent, str(mark), child]}
        t = board.add(self.conn, "slow with a child", to="alpha", strict=True)
        dispatcher.dispatch(self.conn, agents={"alpha": agent}, timeout=2, say=lambda l: None)
        failed = [e["text"] for e in self.conn.execute("SELECT text FROM events WHERE task_id = ? AND kind = 'failed'", (t,))]
        self.assertEqual(failed[0], "timed out after 2s")
        self.assertTrue(mark.exists())  # the child was working before the timeout
        time.sleep(0.5)
        size = mark.stat().st_size
        time.sleep(0.5)
        self.assertEqual(mark.stat().st_size, size)  # and stopped when the run timed out

    @unittest.skipIf(sys.platform == "win32", "os.killpg is POSIX")
    def test_ctrl_c_on_the_dispatcher_stops_the_running_agent(self):
        # The agents run in their own process groups, so Ctrl+C on the dispatcher
        # does not reach them by itself: it must stop them before it exits.
        pidfile = Path(self.tmp.name) / "agent.pid"
        slow = {"cmd": [PY, "-c", "import os, sys, time; open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(30)",
                        str(pidfile)]}
        board.add(self.conn, "first", to="alpha", strict=True)
        board.add(self.conn, "second", to="beta", strict=True)

        def say(line):
            if "-> beta" in line:  # alpha was started; wait until its process is really there
                end = time.time() + 5
                while not pidfile.exists() and time.time() < end:
                    time.sleep(0.02)
                raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            dispatcher.dispatch(self.conn, agents={"alpha": slow, "beta": slow}, timeout=30, jobs=2, say=say)
        self.assertTrue(pidfile.exists())  # the agent really started before the Ctrl+C
        pid = int(pidfile.read_text())
        end = time.time() + 5
        while time.time() < end:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break  # the agent is gone
            time.sleep(0.05)
        else:
            self.fail(f"agent {pid} is still running after Ctrl+C on the dispatcher")


class CancelRunningTest(Base):
    """cancel --stop ends the run of a task, and nobody tries it again."""

    def cancel_while_running(self, meanwhile):
        """Run a task, call meanwhile(task) once its agent has started, and return (task, seconds it took, lines said)."""
        mark = Path(self.tmp.name) / "started"
        slow = {"cmd": [PY, "-c", "import sys, time; open(sys.argv[1], 'w').close(); print('usage limit', flush=True); time.sleep(30)",
                        str(mark)]}
        t = board.add(self.conn, "x")
        said, began, real = [], time.monotonic(), dispatcher.wait

        def wait(running, **kw):
            end = time.monotonic() + 20
            while not mark.exists() and time.monotonic() < end:
                time.sleep(0.02)
            mark.unlink()
            meanwhile(t)
            return real(running, **kw)
        with mock.patch.object(dispatcher, "STOP_EVERY", 0.1), mock.patch.object(dispatcher, "wait", wait):
            dispatcher.dispatch(self.conn, agents={"alpha": slow}, timeout=30, say=said.append,
                                hooks={kind: [PY, "-c", "import sys; open(sys.argv[1], 'w').close()",
                                              str(Path(self.tmp.name) / "hook")] for kind in ("failed", "limited", "done")})
        return t, time.monotonic() - began, said

    def test_the_run_is_stopped_and_not_tried_again(self):
        t, took, said = self.cancel_while_running(lambda t: board.cancel(self.conn, t, stop=True))
        self.assertLess(took, 15)
        self.assertEqual(self.status(t), "cancelled")
        self.assertEqual([kind for _, kind in self.kinds(t)], ["created", "claimed", "cancelled", "run"])
        self.assertIn(f"{t} was cancelled while alpha ran it", said)
        self.assertTrue(routing.is_up(self.conn, "alpha"))
        self.assertFalse((Path(self.tmp.name) / "hook").exists())

    def test_a_task_reopened_at_once_still_loses_the_old_run(self):
        def again(t):
            board.cancel(self.conn, t, stop=True)
            self.assertFalse(board.reopen(self.conn, t))  # the old run may still be going
            self.assertGreater(board.stopping(self.conn, t), 5)
            self.conn.execute("UPDATE tasks SET claim_expires = ?", (db.now() - 1,))
            self.assertTrue(board.reopen(self.conn, t))
        t, took, _ = self.cancel_while_running(again)
        self.assertLess(took, 15)
        self.assertEqual(self.status(t), "ready")

    def test_a_busy_dispatcher_stops_the_run_all_the_same(self):
        left = []

        def busy(t):  # on the dispatcher's own thread, as a slow check, hook or commit would be
            board.cancel(self.conn, t, stop=True)
            end = time.monotonic() + 10
            while runner._named and time.monotonic() < end:
                time.sleep(0.05)
            left.append(list(runner._named))
        self.cancel_while_running(busy)
        self.assertEqual(left, [[]])

    def test_a_cancel_just_before_the_failure_is_recorded_rests_nobody(self):
        t, real = board.add(self.conn, "x"), dispatcher.classify

        def late(text):
            board.cancel(self.conn, t, stop=True)
            return real(text)
        with mock.patch.object(dispatcher, "classify", late):
            self.dispatch({"alpha": {"cmd": [PY, "-c", "import sys; sys.exit('usage limit')"]}})
        self.assertEqual(self.status(t), "cancelled")
        self.assertTrue(routing.is_up(self.conn, "alpha"))

    def test_deleting_a_cancelled_task_stops_its_run_too(self):
        def gone(t):
            board.cancel(self.conn, t, stop=True)
            board.delete(self.conn, [t])
        t, took, _ = self.cancel_while_running(gone)
        self.assertLess(took, 15)
        self.assertIsNone(db.get(self.conn, t))

    def test_a_task_cancelled_before_its_agent_starts_is_not_started(self):
        t, mark = board.add(self.conn, "x"), Path(self.tmp.name) / "ran"

        def slow_git(conn, task_id):
            board.cancel(conn, task_id, stop=True)
            return 1
        with mock.patch.object(dispatcher, "attempt_number", slow_git):
            self.dispatch({"alpha": {"cmd": [PY, "-c", "import sys; open(sys.argv[1], 'w').close()", str(mark)]}})
        self.assertEqual(self.status(t), "cancelled")
        self.assertFalse(mark.exists())

    def test_the_watcher_goes_on_after_the_board_could_not_be_opened(self):
        real, failed = dispatcher.sqlite3.connect, []

        def connect(*args, **kw):
            if not failed:
                failed.append(1)
                raise dispatcher.sqlite3.OperationalError("unable to open database file")
            return real(*args, **kw)
        with mock.patch.object(dispatcher.sqlite3, "connect", connect):
            _, took, _ = self.cancel_while_running(lambda t: board.cancel(self.conn, t, stop=True))
        self.assertEqual(failed, [1])
        self.assertLess(took, 15)

    def test_an_earlier_cancel_does_not_stop_a_later_run(self):
        t = board.add(self.conn, "x")
        board.cancel(self.conn, t)
        board.reopen(self.conn, t)
        with mock.patch.object(dispatcher, "STOP_EVERY", 0.05):
            self.dispatch({"alpha": {"cmd": [PY, "-c", "import time; time.sleep(0.5); print('fine')"]}})
        self.assertEqual(self.status(t), "done")

    def test_the_command_needs_stop_for_a_running_task(self):
        t = board.add(self.conn, "x")
        token = board.claim(self.conn, t, "alpha")
        with mock.patch.dict(os.environ, {"MINION_AGENTS_DB": self.db_path}), contextlib.redirect_stdout(io.StringIO()) as out:
            with self.assertRaises(SystemExit) as refused:
                cli.main(["cancel", t])
            self.assertIn("--stop", str(refused.exception))
            self.assertEqual(self.status(t), "running")
            cli.main(["cancel", t, "--stop"])
            with self.assertRaises(SystemExit) as early:
                cli.main(["reopen", t])
            self.assertIn("try again in", str(early.exception))
        self.assertIn("stay changed", " ".join(out.getvalue().split()))
        self.assertFalse(board.done(self.conn, t, "alpha", "late", token))
        self.assertEqual(self.status(t), "cancelled")


class RootsTest(Base):
    """$roots in agents.json: the folders an edit task may point at."""

    EDITOR = {"cmd": OK["cmd"], "cmd_edit": [PY, "-c", "print('ran the edit command')"]}

    def setUp(self):
        super().setUp()
        self.inside = Path(self.tmp.name) / "code" / "app"
        self.inside.mkdir(parents=True)
        self.outside = Path(self.tmp.name) / "elsewhere"
        self.outside.mkdir()
        agents_file = Path(self.tmp.name) / "agents.json"
        agents_file.write_text(json.dumps({"$roots": [str(Path(self.tmp.name) / "code")], "alpha": self.EDITOR}))
        patcher = mock.patch.dict(os.environ, {"MINION_AGENTS_DB": self.db_path, "MINION_AGENTS_AGENTS": str(agents_file)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def refused(self, *args):
        with self.assertRaises(SystemExit) as stop, contextlib.redirect_stderr(io.StringIO()):
            cli.main(list(args))
        return str(stop.exception)

    def test_add_refuses_an_edit_task_outside_the_roots(self):
        message = self.refused("add", "x", "--edit", "--cwd", str(self.outside))
        self.assertIn("outside $roots", message)
        self.assertIn(str(Path(self.tmp.name) / "code"), message)
        self.assertIn("outside $roots", self.refused("add", "x", "--commit", "--cwd", str(self.outside)))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            cli.main(["add", "fine", "--edit", "--cwd", str(self.inside)])
            cli.main(["add", "reading is fine anywhere", "--cwd", str(self.outside)])
        self.assertEqual(len(out.getvalue().split()), 2)

    def test_dispatch_blocks_an_edit_task_outside_the_roots(self):
        outside = board.add(self.conn, "sneaked in", cwd=str(self.outside), edit=True)
        inside = board.add(self.conn, "fine", cwd=str(self.inside), edit=True)
        bare = board.add(self.conn, "no folder: runs next to the board", edit=True)
        dispatcher.dispatch(self.conn, timeout=30, say=lambda l: None)  # agents, hooks and roots from the file
        self.assertEqual(self.status(outside), "blocked")
        reason = self.conn.execute("SELECT text FROM events WHERE task_id = ? AND kind = 'blocked'", (outside,)).fetchone()
        self.assertIn("outside $roots", reason["text"])
        self.assertEqual(self.status(inside), "done")
        self.assertEqual(self.status(bare), "blocked")

    def test_no_roots_means_any_folder(self):
        t = board.add(self.conn, "anywhere", cwd=str(self.outside), edit=True)
        self.dispatch({"alpha": self.EDITOR})  # agents given by hand: no roots
        self.assertEqual(self.status(t), "done")
        self.assertIsNone(agents.outside_roots(str(self.outside), []))

    def test_add_form_refuses_an_edit_task_outside_the_roots(self):
        task_id, message = forms.add_from_answers(self.conn, {"title": "x", "level": "e", "cwd": str(self.outside)})
        self.assertIsNone(task_id)
        self.assertIn("outside $roots", message)
        task_id, _ = forms.add_from_answers(self.conn, {"title": "fine", "level": "e", "cwd": str(self.inside)})
        self.assertEqual(db.get(self.conn, task_id)["edit"], 1)
        task_id, _ = forms.add_from_answers(self.conn, {"title": "reading is fine anywhere", "cwd": str(self.outside)})
        self.assertIsNotNone(task_id)

    def test_add_form_cancels_on_a_bad_agents_file_instead_of_closing_the_ui(self):
        agents_file = Path(self.tmp.name) / "agents.json"
        agents_file.write_text('{"$roots": "not a list", "alpha": {"cmd": ["x"]}}')
        task_id, message = forms.add_from_answers(self.conn, {"title": "x"})
        self.assertIsNone(task_id)
        self.assertTrue(message.startswith("cancelled: "))
        self.assertIn("$roots must be a list of folders", message)
        agents_file.write_text("{not json")
        task_id, message = forms.add_from_answers(self.conn, {"title": "x"})
        self.assertIsNone(task_id)
        self.assertTrue(message.startswith("cancelled: "))

    def test_follow_inherits_the_folder_for_the_roots_check(self):
        earlier = board.add(self.conn, "earlier", cwd=str(self.outside))
        self.assertIn("outside $roots", self.refused("add", "x", "--edit", "--follow", earlier))

    def test_a_tilde_folder_inside_the_roots_is_stored_expanded(self):
        with mock.patch.dict(os.environ, {"HOME": self.tmp.name, "USERPROFILE": self.tmp.name}), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            cli.main(["add", "tilde", "--edit", "--cwd", "~/code/app"])
        self.assertEqual(db.get(self.conn, out.getvalue().strip())["cwd"], str(self.inside))


def crowd(size, limit):
    """Marks itself running, waits up to 1.5 s until `size` runs are going, fails if more than `limit` run at once."""
    code = ("import os, sys, time, secrets; d = os.path.join(sys.argv[1], 'crowd'); os.makedirs(d, exist_ok=True)\n"
            "me = os.path.join(d, secrets.token_hex(4)); open(me, 'w').close(); end = time.time() + 1.5\n"
            "while len(os.listdir(d)) < int(sys.argv[2]) and time.time() < end: time.sleep(0.02)\n"
            "peak = len(os.listdir(d)); time.sleep(0.2); os.remove(me)\n"
            "sys.exit('%d at once' % peak) if peak > int(sys.argv[3]) else print('peak %d' % peak)")
    return [PY, "-c", code, "{board}", str(size), str(limit)]


class ParallelTest(Base):
    """Several runs of one agent at once. (No braces in fake agents' code: the dispatcher fills {placeholders}.)"""
    run_jobs = JobsTest.run_jobs

    def test_one_agent_runs_several_tasks_at_once(self):
        ids = [board.add(self.conn, f"task {i}", to="alpha", strict=True) for i in range(3)]
        self.run_jobs({"alpha": {"cmd": crowd(3, 3), "parallel": 3}}, jobs=5)
        self.assertEqual({db.get(self.conn, t)["result"] for t in ids}, {"peak 3"})

    def test_parallel_is_a_ceiling(self):
        ids = [board.add(self.conn, f"task {i}", to="alpha", strict=True) for i in range(4)]
        self.run_jobs({"alpha": {"cmd": crowd(3, 2), "parallel": 2}}, jobs=5)
        for t in ids:
            self.assertEqual(self.status(t), "done")
            self.assertEqual(db.get(self.conn, t)["result"], "peak 2")

    def test_jobs_still_caps_the_total(self):
        ids = [board.add(self.conn, f"task {i}", to="alpha", strict=True) for i in range(2)]
        self.run_jobs({"alpha": {"cmd": crowd(2, 1), "parallel": 5}}, jobs=1)
        self.assertEqual({db.get(self.conn, t)["result"] for t in ids}, {"peak 1"})



class DeletedDuringPassTest(Base):
    """A task deleted while a pass is under way is skipped or dropped, and the pass carries on."""

    def test_a_listed_task_deleted_before_its_turn_is_skipped(self):
        first = board.add(self.conn, "first", to="alpha", strict=True)
        second = board.add(self.conn, "second", to="alpha", strict=True)
        lines = []

        def say(line):
            lines.append(line)
            if line == f"{first} -> alpha":  # second is still on the pass's list, waiting for alpha
                board.delete(self.conn, [second])

        dispatcher.dispatch(self.conn, agents={"alpha": OK}, timeout=30, jobs=1, say=say)
        self.assertEqual(self.status(first), "done")
        self.assertIsNone(db.get(self.conn, second))
        self.assertIn(f"{second} was deleted; skipped", lines)

    def test_a_task_deleted_the_moment_it_is_done_does_not_crash_the_pass(self):
        t = board.add(self.conn, "deleted when done", to="alpha", strict=True)
        other = board.add(self.conn, "still runs", to="beta", strict=True)
        lines = []

        def say(line):
            lines.append(line)
            if line == f"{t} done by alpha":
                board.delete(self.conn, [t])

        dispatcher.dispatch(self.conn, agents={"alpha": OK, "beta": OK}, timeout=30, jobs=2, say=say,
                            hooks={"done": [PY, "-c", "pass"]})
        self.assertIsNone(db.get(self.conn, t))
        self.assertEqual(self.kinds(t), [])
        self.assertEqual(self.status(other), "done")

    def test_a_run_whose_task_was_deleted_leaves_nothing_behind(self):
        t = board.add(self.conn, "outlives its claim", to="alpha", strict=True)
        hook_ran = Path(self.tmp.name) / "hook-ran"
        lines, real = [], dispatcher.wait

        def wait(*args, **kw):  # as if the claim expired and the task was deleted mid-run
            with db.tx(self.conn):
                self.conn.execute("DELETE FROM events WHERE task_id = ?", (t,))
                self.conn.execute("DELETE FROM tasks WHERE id = ?", (t,))
            return real(*args, **kw)

        hook = [PY, "-c", f"open({str(hook_ran)!r}, 'w')"]
        with mock.patch.object(dispatcher, "wait", wait):
            dispatcher.dispatch(self.conn, agents={"alpha": BROKEN}, timeout=30, say=lines.append, hooks={"failed": hook})
        self.assertIn(f"{t} was deleted while alpha ran it; the result is dropped", lines)
        self.assertEqual(self.kinds(t), [])                        # no orphan run event
        self.assertFalse(hook_ran.exists())                        # no hook for a task that is gone
        self.assertFalse((Path(self.tmp.name) / "runs" / t).exists())  # the trace written after the delete went too


class AfterDispatchTest(Base):
    def test_a_waiting_task_is_not_run_while_its_dependency_is_open(self):
        first = board.add(self.conn, "first", to="away")  # no agent here takes it
        late = board.add(self.conn, "late", after=[first])
        self.dispatch({"a": OK})
        self.assertEqual((self.status(first), self.status(late)), ("ready", "ready"))
        self.assertEqual(self.kinds(late), [("human", "created")])

    def test_a_chain_runs_in_one_pass_in_order(self):
        first = board.add(self.conn, "first")
        second = board.add(self.conn, "second", after=[first])
        third = board.add(self.conn, "third", after=[second, first])
        self.dispatch({"a": OK})
        self.assertEqual([self.status(t) for t in (first, second, third)], ["done"] * 3)
        rows = self.conn.execute("SELECT task_id FROM events WHERE kind = 'claimed' ORDER BY id")
        self.assertEqual([r["task_id"] for r in rows], [first, second, third])

    def test_a_dependency_that_fails_leaves_the_waiting_task_unclaimed(self):
        first = board.add(self.conn, "first")
        late = board.add(self.conn, "late", after=[first])
        self.dispatch({"a": BROKEN})
        self.assertEqual(self.status(late), "ready")
        self.assertNotIn("claimed", [k for _, k in self.kinds(late)])


def py(code):
    """A shell command running `code` with this Python; the code must not use double quotes."""
    return f'"{PY}" -c "{code}"'


class UntilDispatchTest(Base):
    def run_pass(self, **kw):
        dispatcher.dispatch(self.conn, agents={"a": OK}, timeout=30, say=lambda line: None, **kw)

    def check(self, t):
        return self.conn.execute("SELECT * FROM task_checks WHERE task_id = ?", (t,)).fetchone()

    def test_a_passing_check_is_stored_and_the_task_runs_in_the_same_pass(self):
        t = board.add(self.conn, "build", until=["echo merged"])
        self.run_pass()
        self.assertEqual(self.status(t), "done")
        row = self.check(t)
        self.assertEqual((row["last_exit"], row["last_line"]), (0, "merged"))
        self.assertIsNotNone(row["passed_at"])

    def test_a_passed_check_never_runs_again(self):
        mark = Path(self.tmp.name) / "runs.txt"
        t = board.add(self.conn, "build", until=[py(f"open(r'{mark}', 'a').write('x')")])
        self.run_pass()
        board.reopen(self.conn, t)
        self.run_pass()
        self.assertEqual(mark.read_text(), "x")
        self.assertEqual(self.status(t), "done")

    def test_a_failing_check_leaves_the_task_waiting_and_is_tried_again_next_pass(self):
        flag = Path(self.tmp.name) / "merged"
        t = board.add(self.conn, "build", until=[py(f"import sys, os; print('not yet'); sys.exit(0 if os.path.exists(r'{flag}') else 3)")])
        self.run_pass()
        row = self.check(t)
        self.assertEqual((self.status(t), row["last_exit"], row["last_line"], row["passed_at"]), ("ready", 3, "not yet", None))
        self.assertEqual(view.shown_status(db.get(self.conn, t)), "waiting")
        self.assertNotIn("claimed", [k for _, k in self.kinds(t)])
        flag.write_text("")
        self.run_pass()
        self.assertEqual(self.status(t), "done")

    def test_a_check_that_outlives_the_timeout_is_killed(self):
        t = board.add(self.conn, "build", until=[py("import time; time.sleep(30)")])
        started = time.time()
        self.run_pass(check_timeout=0.5)
        self.assertLess(time.time() - started, 10)
        row = self.check(t)
        self.assertEqual(row["last_exit"], 124)
        self.assertIn("timed out", row["last_line"])
        self.assertEqual(self.status(t), "ready")

    def test_checks_run_only_for_tasks_that_are_otherwise_claimable(self):
        mark = Path(self.tmp.name) / "ran.txt"
        cmd = py(f"open(r'{mark}', 'a').write('x')")
        first = board.add(self.conn, "first", to="away")
        board.add(self.conn, "held", until=[cmd], hold=True)
        board.add(self.conn, "waits on first", until=[cmd], after=[first])
        self.run_pass()
        self.assertFalse(mark.exists())

    def test_a_dry_run_runs_no_check(self):
        mark = Path(self.tmp.name) / "ran.txt"
        board.add(self.conn, "x", until=[py(f"open(r'{mark}', 'a').write('x')")])
        self.run_pass(dry_run=True)
        self.assertFalse(mark.exists())

    def test_a_check_whose_output_is_not_text_does_not_stop_the_pass(self):
        other = board.add(self.conn, "other")
        t = board.add(self.conn, "build", until=[py("import sys; sys.stdout.buffer.write(bytes([255, 254, 129])); sys.exit(1)")])
        self.run_pass()
        self.assertEqual((self.status(other), self.check(t)["last_exit"]), ("done", 1))

    def test_a_check_another_dispatcher_is_running_is_left_alone(self):
        mark = Path(self.tmp.name) / "ran.txt"
        t = board.add(self.conn, "build", until=[py(f"open(r'{mark}', 'a').write('x')")])
        self.conn.execute("UPDATE task_checks SET lease_until = ?", (time.time() + 60,))
        self.run_pass()
        self.assertFalse(mark.exists())
        self.conn.execute("UPDATE task_checks SET lease_until = ?", (time.time() - 1,))  # that dispatcher died
        self.run_pass()
        self.assertEqual((mark.read_text(), self.status(t)), ("x", "done"))

    def test_an_interrupted_check_is_free_for_the_next_dispatcher(self):
        t = board.add(self.conn, "build", until=["echo ok"])
        with mock.patch.object(dispatcher, "run_check", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.run_pass()
        self.run_pass()
        self.assertEqual(self.status(t), "done")

    def test_loops_share_one_gap_between_tries_of_a_check(self):
        mark = Path(self.tmp.name) / "ran.txt"
        board.add(self.conn, "build", until=[py(f"import sys; open(r'{mark}', 'a').write('x'); sys.exit(1)")])
        for _ in range(3):
            self.run_pass(check_every=30)
        self.assertEqual(mark.read_text(), "x")
        self.conn.execute("UPDATE task_checks SET last_run_at = last_run_at - 31")
        self.run_pass(check_every=30)
        self.assertEqual(mark.read_text(), "xx")

    def test_a_check_is_not_run_for_a_task_cancelled_while_an_earlier_check_ran(self):
        board.add(self.conn, "first", until=["one"])
        t = board.add(self.conn, "second", until=["two"])
        ran = []

        def fake(command, cwd, timeout):
            ran.append(command)
            board.cancel(self.conn, t)
            return 1, ""
        with mock.patch.object(dispatcher, "run_check", fake):
            self.run_pass()
        self.assertEqual(ran, ["one"])

    def test_a_check_in_a_folder_that_is_gone_is_not_run_elsewhere(self):
        gone = Path(self.tmp.name) / "gone"
        mark = Path(self.tmp.name) / "ran.txt"
        t = board.add(self.conn, "build", cwd=str(gone), until=[py(f"open(r'{mark}', 'a').write('x')")])
        self.run_pass()
        self.assertFalse(mark.exists())
        self.assertIn("no folder", self.check(t)["last_line"])
        self.assertEqual(self.status(t), "ready")

    def test_a_check_still_runs_for_an_agent_a_person_starts_by_hand(self):
        t = board.add(self.conn, "by hand", to="desktop", until=["echo merged"])  # not in this dispatcher's agents
        self.run_pass()
        self.assertIsNotNone(self.check(t)["passed_at"])
        self.assertEqual(board.claim_next(self.conn, "desktop")[0], t)

    def test_a_locked_board_while_a_check_is_recorded_does_not_stop_the_pass(self):
        first = board.add(self.conn, "first")
        t = board.add(self.conn, "waits", after=[first], until=["echo ok"])
        other = board.add(self.conn, "other")
        real, locked = dispatcher.run_check, []

        def check_then_lock(*args):
            locked.append(True)
            return real(*args)

        real_tx = dispatcher.tx

        def tx(conn):
            if locked:
                locked.clear()
                raise sqlite3.OperationalError("database is locked")
            return real_tx(conn)
        said = []
        with mock.patch.object(dispatcher, "run_check", check_then_lock), mock.patch.object(dispatcher, "tx", tx):
            dispatcher.dispatch(self.conn, agents={"a": OK}, timeout=30, say=said.append)
        self.assertEqual((self.status(other), self.status(t)), ("done", "ready"))
        self.assertTrue([line for line in said if "database is locked" in line], said)

    def test_a_locked_board_when_a_task_starts_does_not_stop_the_others(self):
        unlucky, lucky = board.add(self.conn, "unlucky"), board.add(self.conn, "lucky")
        real = dispatcher.claim

        def claim(conn, task_id, *args, **kw):
            if task_id == unlucky:
                raise sqlite3.OperationalError("database is locked")
            return real(conn, task_id, *args, **kw)
        with mock.patch.object(dispatcher, "claim", claim):
            self.run_pass()
        self.assertEqual((self.status(unlucky), self.status(lucky)), ("ready", "done"))

    def test_checks_run_one_at_a_time_and_a_dependency_finishing_releases_its_check(self):
        first = board.add(self.conn, "first")
        t = board.add(self.conn, "second", after=[first], until=["echo ok", "echo also ok"])
        self.run_pass()
        self.assertEqual([self.status(first), self.status(t)], ["done", "done"])


if __name__ == "__main__":
    unittest.main()
