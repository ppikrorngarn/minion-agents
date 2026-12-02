"""Tests for nextrunner. Run: python3 -m unittest -v   (from the repo root, with src on the path: PYTHONPATH=src, or uv run)"""
import contextlib
import io
import json
import multiprocessing
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from nextrunner import agents, board, cli, config, db, dispatcher, forms, limits, routing, runner, view

PY = sys.executable
OK = {"cmd": [PY, "-c", "print('reply from a working agent')"]}
ECHO = {"cmd": [PY, "-c", "import sys; print(sys.argv[1])", "{prompt}"]}
LIMITED = {"cmd": [PY, "-c", "import sys; sys.exit(\"You've hit your usage limit. Try again at 5pm.\")"]}
BROKEN = {"cmd": [PY, "-c", "import sys; sys.exit('segfault in tool')"]}

RACERS, ROUNDS = 3, 1000


def racer(db_path, name, ids, barrier, results):
    conn = db.connect(db_path)
    won, slowest = 0, 0.0
    for task_id in ids:
        barrier.wait()  # all racers go for the same task at the same moment
        t = time.perf_counter()
        won += bool(board.claim(conn, task_id, name))
        slowest = max(slowest, time.perf_counter() - t)
    results.put((name, won, slowest))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = str(Path(self.tmp.name) / "board.db")
        self.conn = db.connect(self.db_path)
        self.addCleanup(self.conn.close)

    def status(self, task_id):
        return db.get(self.conn, task_id)["status"]

    def kinds(self, task_id):
        rows = self.conn.execute("SELECT agent, kind FROM events WHERE task_id = ? ORDER BY id", (task_id,))
        return [(r["agent"], r["kind"]) for r in rows]

    def dispatch(self, agents):
        dispatcher.dispatch(self.conn, agents=agents, timeout=30, say=lambda line: None)


class BoardTest(Base):
    def test_claim_note_beat_done(self):
        t = board.add(self.conn, "write the report", by="human")
        self.assertTrue(board.claim(self.conn, t, "alpha"))
        board.note(self.conn, t, "alpha", "checkpoint: outline done")
        self.assertTrue(board.beat(self.conn, t, "alpha"))
        self.assertTrue(board.done(self.conn, t, "alpha", "report is in docs/report.md"))
        task = db.get(self.conn, t)
        self.assertEqual((task["status"], task["result"]), ("done", "report is in docs/report.md"))
        self.assertEqual([k for _, k in self.kinds(t)], ["created", "claimed", "note", "beat", "done"])

    def test_second_claim_is_refused(self):
        t = board.add(self.conn, "one task")
        self.assertTrue(board.claim(self.conn, t, "alpha"))
        self.assertFalse(board.claim(self.conn, t, "beta"))
        self.assertEqual(db.get(self.conn, t)["claimed_by"], "alpha")

    def test_expired_claim_can_be_taken_without_any_daemon(self):
        t = board.add(self.conn, "agent dies mid-task")
        self.assertTrue(board.claim(self.conn, t, "alpha", ttl=0.1))
        time.sleep(0.2)
        self.assertTrue(board.claim(self.conn, t, "beta"))
        # The agent that lost the task cannot finish or extend it any more.
        self.assertFalse(board.done(self.conn, t, "alpha", "late result"))
        self.assertFalse(board.beat(self.conn, t, "alpha"))
        self.assertTrue(board.done(self.conn, t, "beta", "finished by beta"))

    def test_task_for_one_agent_needs_steal(self):
        t = board.add(self.conn, "needs a tool only alpha has", to="alpha")
        self.assertFalse(board.claim(self.conn, t, "beta"))
        self.assertTrue(board.claim(self.conn, t, "beta", steal=True))

    def test_next_takes_oldest_task_meant_for_me(self):
        board.add(self.conn, "for alpha only", to="alpha")
        mine = board.add(self.conn, "for anyone")
        self.assertEqual(board.claim_next(self.conn, "beta")[0], mine)
        self.assertIsNone(board.claim_next(self.conn, "beta"))

    def test_old_claim_cannot_finish_after_same_name_retakes(self):
        t = board.add(self.conn, "claim expires, same name takes it again")
        first = board.claim(self.conn, t, "alpha", ttl=0.1)
        time.sleep(0.2)
        second = board.claim(self.conn, t, "alpha")
        self.assertTrue(second)
        self.assertNotEqual(first, second)
        self.assertFalse(board.done(self.conn, t, "alpha", "stale", token=first))
        self.assertFalse(board.beat(self.conn, t, "alpha", token=first))
        self.assertFalse(board.release(self.conn, t, "alpha", token=first))
        self.assertTrue(board.done(self.conn, t, "alpha", "fresh", token=second))
        self.assertEqual(db.get(self.conn, t)["result"], "fresh")

    def test_release_puts_task_back(self):
        t = board.add(self.conn, "hand back")
        board.claim(self.conn, t, "alpha")
        self.assertFalse(board.release(self.conn, t, "beta"))
        self.assertTrue(board.release(self.conn, t, "alpha", "need a human"))
        self.assertEqual(self.status(t), "ready")

    def test_failed_agents_names_who_failed_and_reopen_forgets_them(self):
        t = board.add(self.conn, "who failed")
        board.claim(self.conn, t, "alpha")
        board.release(self.conn, t, "alpha", "segfault in tool", kind="failed")
        board.claim(self.conn, t, "beta")
        board.release(self.conn, t, "beta", "out of credits", kind="limited")  # a limit is not a failure
        self.assertEqual(board.failed_agents(self.conn, t), {"alpha"})
        board.claim(self.conn, t, "beta")
        board.done(self.conn, t, "beta", "finished")
        self.assertTrue(board.reopen(self.conn, t))
        self.assertEqual(board.failed_agents(self.conn, t), set())  # every agent may try again

    def test_attempt_number_counts_claims(self):
        t = board.add(self.conn, "count the claims")
        self.assertEqual(board.attempt_number(self.conn, t), 0)
        board.claim(self.conn, t, "alpha")
        board.release(self.conn, t, "alpha", "segfault in tool", kind="failed")
        board.claim(self.conn, t, "beta")
        self.assertEqual(board.attempt_number(self.conn, t), 2)

    def test_notes_for_prompt_keeps_notes_and_failures_in_order(self):
        t = board.add(self.conn, "handoff")
        board.note(self.conn, t, "human", "the branch is fix/login")
        board.claim(self.conn, t, "alpha")
        board.release(self.conn, t, "alpha", "segfault in tool", kind="failed")
        board.claim(self.conn, t, "beta")
        board.release(self.conn, t, "beta", "out of credits", kind="limited")
        board.claim(self.conn, t, "gamma")
        board.release(self.conn, t, "gamma", "need a human")
        board.note(self.conn, t, "gamma", "")  # an empty note says nothing, so it is left out
        rows = [(r["agent"], r["kind"], r["text"]) for r in board.notes_for_prompt(self.conn, t)]
        self.assertEqual(rows, [("human", "note", "the branch is fix/login"),
                                ("alpha", "failed", "segfault in tool"),
                                ("beta", "limited", "out of credits"),
                                ("gamma", "released", "need a human")])

    def test_events_are_indexed_by_task(self):
        sql = self.conn.execute("SELECT sql FROM sqlite_master WHERE name = 'events_task'").fetchone()["sql"]
        self.assertIn("events(task_id, at)", sql)
        plan = " ".join(r["detail"] for r in self.conn.execute("EXPLAIN QUERY PLAN SELECT MAX(at) FROM events WHERE task_id = 't_x'"))
        self.assertIn("events_task", plan)  # board_view's per-task last-event lookup goes through the index, not a scan

    def test_old_board_gains_the_events_index(self):
        old_path = str(Path(self.tmp.name) / "old.db")
        old = db.connect(old_path)
        old.execute("DROP INDEX events_task")  # board made before the index
        old.close()
        conn = db.connect(old_path)
        self.addCleanup(conn.close)
        self.assertTrue(conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'events_task'").fetchone())

    def test_race_has_exactly_one_winner_per_task(self):
        ids = [board.add(self.conn, f"race {i}") for i in range(ROUNDS)]
        ctx = multiprocessing.get_context("spawn")
        barrier, results = ctx.Barrier(RACERS), ctx.Queue()
        procs = [ctx.Process(target=racer, args=(self.db_path, f"agent{n}", ids, barrier, results)) for n in range(RACERS)]
        started = time.perf_counter()
        for proc in procs:
            proc.start()
        scores = [results.get(timeout=120) for _ in procs]
        for proc in procs:
            proc.join()
        elapsed = time.perf_counter() - started
        holders = [r["claimed_by"] for r in self.conn.execute("SELECT claimed_by FROM tasks")]
        self.assertEqual(sum(won for _, won, _ in scores), ROUNDS)  # no task was won twice
        self.assertTrue(all(holders))                                # and none was left unclaimed
        print(f"\n  race: {ROUNDS} tasks x {RACERS} racers in {elapsed:.2f}s; "
              f"wins {dict((n, w) for n, w, _ in scores)}; slowest single claim {max(s for *_, s in scores) * 1000:.1f} ms")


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

        with mock.patch("nextrunner.dispatcher.pick_agent", pick):
            dispatcher.dispatch(self.conn, agents={"alpha": BROKEN}, timeout=30, say=said.append,
                                hooks={"blocked": hook})
        self.assertEqual((self.status(t), db.get(self.conn, t)["claimed_by"]), ("running", "human"))
        self.assertNotIn(("dispatcher", "blocked"), self.kinds(t))
        self.assertFalse(hook_path.exists())
        self.assertFalse(any("blocked" in line for line in said), said)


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

        with mock.patch("nextrunner.dispatcher.done", done):
            said = self.run_jobs({"alpha": OK, "beta": OK}, jobs=2)
        self.assertEqual((self.status(b), db.get(self.conn, b)["result"]), ("done", "reply from a working agent"))
        self.assertEqual(self.status(a), "running")
        self.assertTrue(any("board write failed" in line for line in said), said)

    def test_jobs_below_one_is_refused(self):
        with mock.patch.dict(os.environ, {"NEXTRUNNER_DB": self.db_path}), self.assertRaises(SystemExit), \
                contextlib.redirect_stderr(io.StringIO()):
            cli.main(["dispatch", "--jobs", "0"])

    def test_loop_must_be_a_number_of_seconds_above_0(self):
        for loop in ("0", "-5", "nan", "inf"):
            err = io.StringIO()
            with self.subTest(loop=loop), mock.patch.dict(os.environ, {"NEXTRUNNER_DB": self.db_path}), \
                    self.assertRaises(SystemExit) as stop, contextlib.redirect_stderr(err):
                cli.main(["dispatch", "--loop", loop])
            self.assertEqual(stop.exception.code, 2)
            self.assertIn("--loop must be", err.getvalue())


if __name__ == "__main__":
    unittest.main()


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
        with mock.patch.dict(os.environ, {"NEXTRUNNER_DB": self.db_path}), contextlib.redirect_stdout(io.StringIO()) as out:
            cli.main(["show", t])
        self.assertRegex(out.getvalue(), r"alpha\s+run\s+\d+s exit=0 log=")


class CancelTest(Base):
    """nextrunner cancel takes a task off the board; reopen brings it back."""

    def test_cancel_from_ready_held_blocked_and_expired(self):
        ready = board.add(self.conn, "ready")
        held = board.add(self.conn, "held", hold=True)
        blocked = board.add(self.conn, "blocked")
        self.conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = ?", (blocked,))
        died = board.add(self.conn, "died", to="alpha")
        board.claim(self.conn, died, "alpha", ttl=0.01)
        time.sleep(0.05)
        for t in (ready, held, blocked, died):
            with self.subTest(t):
                self.assertTrue(board.cancel(self.conn, t, by="wasin", reason="changed my mind"))
                task = db.get(self.conn, t)
                self.assertEqual((task["status"], task["claimed_by"], task["held"]), ("cancelled", None, 0))
                self.assertEqual(view.shown_status(task), "cancelled")
                self.assertIn(("wasin", "cancelled"), self.kinds(t))
        self.dispatch({"alpha": OK})  # nothing to run
        self.assertEqual({self.status(t) for t in (ready, held, blocked, died)}, {"cancelled"})

    def test_running_done_and_cancelled_tasks_are_left_alone(self):
        running = board.add(self.conn, "running")
        board.claim(self.conn, running, "alpha", ttl=600)
        done = board.add(self.conn, "done")
        board.claim(self.conn, done, "alpha"); board.done(self.conn, done, "alpha", "ok")
        gone = board.add(self.conn, "gone")
        board.cancel(self.conn, gone)
        for t in (running, done, gone):
            with self.subTest(t):
                self.assertFalse(board.cancel(self.conn, t))
        self.assertEqual(self.status(running), "running")

    def test_reopen_undoes_a_cancel(self):
        t = board.add(self.conn, "x")
        board.cancel(self.conn, t)
        self.assertTrue(board.reopen(self.conn, t))
        self.assertEqual(self.status(t), "ready")
        self.dispatch({"alpha": OK})
        self.assertEqual(self.status(t), "done")

    def test_cancelled_tasks_leave_the_lists_like_done_ones(self):
        gone, kept = board.add(self.conn, "gone"), board.add(self.conn, "kept")
        board.cancel(self.conn, gone)
        env = mock.patch.dict(os.environ, {"NEXTRUNNER_DB": self.db_path})
        with env, contextlib.redirect_stdout(io.StringIO()) as out:
            cli.main(["list"])
        self.assertNotIn(gone, out.getvalue()); self.assertIn(kept, out.getvalue())
        with env, contextlib.redirect_stdout(io.StringIO()) as out:
            cli.main(["list", "--all"])
        self.assertIn("cancelled", out.getvalue())
        screen = view.render_status(self.conn, width=200)
        self.assertIn("1 ready, 1 cancelled in the last hour", screen)
        self.conn.execute("UPDATE tasks SET updated_at = updated_at - 7200 WHERE id = ?", (gone,))
        self.assertNotIn(gone, view.render_status(self.conn, width=200).split("latest:")[0])
        with env, contextlib.redirect_stdout(io.StringIO()) as out:
            cli.main(["cancel", kept, "--reason", "nah", "--by", "wasin"])
        self.assertEqual(self.status(kept), "cancelled")
        with env, self.assertRaises(SystemExit) as stop:
            cli.main(["cancel", kept])
        self.assertIn("already cancelled", str(stop.exception))

    def test_old_board_is_rebuilt_to_allow_cancelled(self):
        path = Path(self.tmp.name) / "old.db"
        old = sqlite3.connect(path)
        old.executescript(db.SCHEMA.replace("'blocked', 'cancelled'", "'blocked'"))
        old.execute("INSERT INTO tasks (id, title, created_by, created_at, updated_at, status, result) "
                    "VALUES ('t_old1', 'kept', 'human', 1, 1, 'done', 'the answer')")
        old.execute("INSERT INTO events (task_id, at, agent, kind, text) VALUES ('t_old1', 1, 'alpha', 'done', 'the answer')")
        old.commit(); old.close()
        conn = db.connect(str(path))
        self.addCleanup(conn.close)
        self.assertIn("'cancelled'", conn.execute("SELECT sql FROM sqlite_master WHERE name = 'tasks'").fetchone()["sql"])
        self.assertEqual(db.get(conn, "t_old1")["result"], "the answer")
        self.assertEqual(conn.execute("SELECT count(*) FROM events WHERE task_id = 't_old1'").fetchone()[0], 1)
        self.assertTrue(path.with_name("old.db.before-cancel").exists())
        t = board.add(conn, "new one")
        self.assertTrue(board.cancel(conn, t))
        # A second open does not rebuild again or touch the backup.
        before = path.with_name("old.db.before-cancel").stat().st_mtime
        db.connect(str(path)).close()
        self.assertEqual(path.with_name("old.db.before-cancel").stat().st_mtime, before)

    def test_backup_before_cancel_includes_rows_still_in_the_wal(self):
        path = Path(self.tmp.name) / "old.db"
        old = sqlite3.connect(path)
        old.execute("PRAGMA journal_mode = WAL")
        old.executescript(db.SCHEMA.replace("'blocked', 'cancelled'", "'blocked'"))
        old.execute("INSERT INTO tasks (id, title, created_by, created_at, updated_at, status, result) "
                    "VALUES ('t_old1', 'kept', 'human', 1, 1, 'done', 'the answer')")
        old.commit()  # committed, but still only in old.db-wal: nothing checkpointed it into the main file
        conn = db.connect(str(path))
        self.addCleanup(conn.close)
        old.close()
        backup = sqlite3.connect(path.with_name("old.db.before-cancel"))
        self.addCleanup(backup.close)
        self.assertEqual(backup.execute("SELECT result FROM tasks WHERE id = 't_old1'").fetchone()[0], "the answer")

    @unittest.skipIf(os.name == "nt", "POSIX file modes")
    def test_backup_before_cancel_is_private_before_sqlite_opens_it(self):
        path = Path(self.tmp.name) / "old.db"
        old = sqlite3.connect(path)
        old.executescript(db.SCHEMA.replace("'blocked', 'cancelled'", "'blocked'"))
        old.commit(); old.close()
        real_connect, modes = sqlite3.connect, []
        def watching_connect(target, *args, **kwargs):
            if str(target).endswith(".before-cancel.tmp"):
                modes.append(Path(target).stat().st_mode & 0o777)
            return real_connect(target, *args, **kwargs)
        with mock.patch.object(db.sqlite3, "connect", watching_connect):
            conn = db.connect(str(path))
        self.addCleanup(conn.close)
        self.assertEqual(modes, [0o600])  # already private when the copy starts
        self.assertEqual(path.with_name("old.db.before-cancel").stat().st_mode & 0o777, 0o600)

    def test_failed_backup_leaves_nothing_and_the_next_open_makes_a_full_one(self):
        path = Path(self.tmp.name) / "old.db"
        old = sqlite3.connect(path)
        old.executescript(db.SCHEMA.replace("'blocked', 'cancelled'", "'blocked'"))
        old.execute("INSERT INTO tasks (id, title, created_by, created_at, updated_at, status, result) "
                    "VALUES ('t_old1', 'kept', 'human', 1, 1, 'done', 'the answer')")
        old.commit(); old.close()
        backup = path.with_name("old.db.before-cancel")
        real_connect = sqlite3.connect
        def failing_connect(target, *args, **kwargs):
            conn = real_connect(target, *args, **kwargs)
            if Path(target) == path and not kwargs:  # widen_status's reader, not the board itself
                conn = mock.Mock(wraps=conn)
                conn.backup.side_effect = sqlite3.OperationalError("disk I/O error")
            return conn
        with mock.patch.object(db.sqlite3, "connect", failing_connect):
            with self.assertRaises(sqlite3.OperationalError):
                db.connect(str(path))
        self.assertFalse(backup.exists())
        tmp = backup.with_name(backup.name + ".tmp")
        self.assertFalse(tmp.exists())
        tmp.write_text("leftover from a failed try")  # must not be mistaken for the copy
        conn = db.connect(str(path))
        self.addCleanup(conn.close)
        self.assertFalse(tmp.exists())
        copy = sqlite3.connect(backup)
        self.addCleanup(copy.close)
        self.assertEqual(copy.execute("SELECT result FROM tasks WHERE id = 't_old1'").fetchone()[0], "the answer")


def opener(db_path, barrier, results):
    barrier.wait()  # both openers go for the same old board at the same moment
    conn = db.connect(db_path)
    results.put(conn.execute("PRAGMA user_version").fetchone()[0])
    conn.close()


class MigrationTest(Base):
    """Schema upgrades are numbered steps; two processes opening an old board take turns."""

    def test_new_board_is_stamped_with_the_current_version(self):
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)

    def test_a_built_board_without_a_version_is_left_alone(self):
        # A board made just before versions were kept: fully built, but user_version is 0.
        self.conn.execute("PRAGMA user_version = 0")
        db.connect(self.db_path).close()
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
        self.assertFalse(Path(self.db_path).with_name("board.db.before-cancel").exists())

    def test_a_board_stamped_partway_still_gets_the_later_steps(self):
        # user_version 3: edit, claim_token and commit_changes are done; the rest is not.
        path = Path(self.tmp.name) / "old.db"
        old = sqlite3.connect(path)
        old.executescript(db.SCHEMA.replace("'blocked', 'cancelled'", "'blocked'")
                          .replace("    follows       TEXT,\n", "")
                          .replace("    held          INTEGER NOT NULL DEFAULT 0,\n", "")
                          .replace("    fanout        TEXT,\n", ""))
        old.execute("PRAGMA user_version = 3")
        old.commit()
        self.assertFalse({"follows", "held", "fanout"} & {c[1] for c in old.execute("PRAGMA table_info(tasks)")})
        old.close()
        conn = db.connect(str(path))
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
        self.assertTrue({"follows", "held", "fanout"} <= {c["name"] for c in conn.execute("PRAGMA table_info(tasks)")})
        self.assertIn("'cancelled'", conn.execute("SELECT sql FROM sqlite_master WHERE name = 'tasks'").fetchone()["sql"])

    def test_a_board_at_the_last_version_runs_only_a_newly_added_step(self):
        spies = [mock.Mock(wraps=step) for step in db.MIGRATIONS]
        extra = mock.Mock()
        with mock.patch.object(db, "MIGRATIONS", spies + [extra]):
            db.connect(self.db_path).close()  # the board is already at SCHEMA_VERSION
        self.assertEqual([s.call_count for s in spies], [0] * db.SCHEMA_VERSION)
        extra.assert_called_once()
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION + 1)

    def test_two_openers_upgrade_an_old_board_at_once(self):
        path = Path(self.tmp.name) / "old.db"
        old = sqlite3.connect(path)
        old.executescript(db.SCHEMA.replace("'blocked', 'cancelled'", "'blocked'")
                          .replace("    fanout        TEXT,\n", ""))
        old.execute("INSERT INTO tasks (id, title, created_by, created_at, updated_at) "
                    "VALUES ('t_old1', 'kept', 'human', 1, 1)")
        old.commit(); old.close()
        ctx = multiprocessing.get_context("spawn")
        barrier, results = ctx.Barrier(2), ctx.Queue()
        procs = [ctx.Process(target=opener, args=(str(path), barrier, results)) for _ in range(2)]
        for proc in procs:
            proc.start()
        versions = [results.get(timeout=60) for _ in procs]
        for proc in procs:
            proc.join()
        self.assertEqual([proc.exitcode for proc in procs], [0, 0])  # neither lost with "duplicate column name"
        self.assertEqual(versions, [db.SCHEMA_VERSION, db.SCHEMA_VERSION])
        conn = db.connect(str(path))
        self.addCleanup(conn.close)
        self.assertEqual(db.get(conn, "t_old1")["title"], "kept")
        self.assertIn("fanout", {c["name"] for c in conn.execute("PRAGMA table_info(tasks)")})
        self.assertTrue(path.with_name("old.db.before-cancel").exists())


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
        with mock.patch.dict(os.environ, {"NEXTRUNNER_HOME": str(home)}):
            self.assertEqual(config.load_config().hooks, {"done": cmd})
            t = board.add(self.conn, "from file", to="alpha")
            dispatcher.dispatch(self.conn, timeout=30, say=lambda l: None)
        self.assertTrue(path.read_text().startswith(f"done | {t} | alpha | from file"))


class FanOutTest(Base):
    """--to twice or more: one strict task per agent, and compare shows the answers together."""

    def cli(self, *args, stdin=None):
        env = mock.patch.dict(os.environ, {"NEXTRUNNER_DB": self.db_path})
        with env, contextlib.redirect_stdout(io.StringIO()) as out, mock.patch("sys.stdin", io.StringIO(stdin or "")):
            cli.main(list(args))
        return out.getvalue()

    def refused(self, *args):
        """What a refused command says: argparse writes to stderr, `need` puts it in the SystemExit."""
        with self.assertRaises(SystemExit) as stop, contextlib.redirect_stderr(io.StringIO()) as err, \
                mock.patch.dict(os.environ, {"NEXTRUNNER_DB": self.db_path}):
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
        env = mock.patch.dict(os.environ, {"NEXTRUNNER_DB": self.db_path})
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
    """nextrunner list --since / --until pick tasks by when they last changed."""

    def run_list(self, *args):
        with mock.patch.dict(os.environ, {"NEXTRUNNER_DB": self.db_path}), contextlib.redirect_stdout(io.StringIO()) as out:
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
                    mock.patch.dict(os.environ, {"NEXTRUNNER_DB": self.db_path}):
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


class HoldTest(Base):
    """A task added with --hold runs only after a person approves it."""

    def test_nobody_may_take_a_held_task(self):
        t = board.add(self.conn, "post the message", to="alpha", hold=True)
        self.assertEqual(view.shown_status(db.get(self.conn, t)), "held")
        self.assertIsNone(board.claim(self.conn, t, "alpha"))
        self.assertIsNone(board.claim(self.conn, t, "beta", steal=True))
        self.assertIsNone(board.claim_next(self.conn, "alpha"))
        self.dispatch({"alpha": OK})
        self.assertEqual(self.kinds(t), [("human", "created")])
        created = self.conn.execute("SELECT text FROM events WHERE task_id = ?", (t,)).fetchone()["text"]
        self.assertIn("held for approval", created)

    def test_ok_lets_it_run_and_records_who_approved_what(self):
        t = board.add(self.conn, "post the message", "the exact text", to="alpha", hold=True)
        self.assertTrue(board.approve(self.conn, t, by="wasin"))
        self.assertEqual(view.shown_status(db.get(self.conn, t)), "ready")
        approved = self.conn.execute("SELECT agent, text FROM events WHERE task_id = ? AND kind = 'approved'", (t,)).fetchone()
        self.assertEqual(approved["agent"], "wasin")
        self.assertEqual(approved["text"], f"brief {board.brief_hash(db.get(self.conn, t))}")
        self.dispatch({"alpha": OK})
        self.assertEqual(self.status(t), "done")

    def test_ok_is_refused_when_nothing_is_held(self):
        t = board.add(self.conn, "plain task")
        self.assertFalse(board.approve(self.conn, t))
        self.assertNotIn(("human", "approved"), self.kinds(t))

    def test_a_held_task_waits_while_others_run(self):
        held = board.add(self.conn, "held one", hold=True)
        free = board.add(self.conn, "free one")
        self.dispatch({"alpha": OK})
        self.assertEqual((self.status(held), self.status(free)), ("ready", "done"))

    def test_cli_add_hold_and_ok(self):
        env = mock.patch.dict(os.environ, {"NEXTRUNNER_DB": self.db_path})
        with env, contextlib.redirect_stdout(io.StringIO()) as out:
            cli.main(["add", "say it", "--hold"])
        t = out.getvalue().strip()
        self.assertEqual(view.shown_status(db.get(self.conn, t)), "held")
        with env, contextlib.redirect_stdout(io.StringIO()) as out:
            cli.main(["list"])
        self.assertIn("held", out.getvalue())
        with env, contextlib.redirect_stdout(io.StringIO()) as out:
            cli.main(["ok", t, "--by", "wasin"])
        self.assertIn(f"approved {t}", out.getvalue())
        with env, self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            cli.main(["ok", t])  # not held any more

    def test_status_explains_held(self):
        board.add(self.conn, "held one", hold=True)
        screen = view.render_status(self.conn, width=200)
        self.assertIn("1 held", screen)
        self.assertIn("nextrunner ok <id>", screen)

    def test_old_board_gains_the_held_column(self):
        path = Path(self.tmp.name) / "old.db"
        old = sqlite3.connect(path)
        old.executescript(db.SCHEMA.replace("    held          INTEGER NOT NULL DEFAULT 0,\n", ""))
        old.close()
        conn = db.connect(str(path))
        self.addCleanup(conn.close)
        self.assertIn("held", {c["name"] for c in conn.execute("PRAGMA table_info(tasks)")})
        t = board.add(conn, "on an old board")
        self.assertEqual(view.shown_status(db.get(conn, t)), "ready")

    def test_add_form_can_hold(self):
        t, _ = forms.add_from_answers(self.conn, {"title": "draft", "hold": True})
        self.assertEqual(db.get(self.conn, t)["held"], 1)
        t, _ = forms.add_from_answers(self.conn, {"title": "draft"})
        self.assertEqual(db.get(self.conn, t)["held"], 0)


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

    def test_timed_out_agent_is_reaped_after_the_communicate_fallback(self):
        proc = mock.Mock()
        proc.communicate.side_effect = subprocess.TimeoutExpired("cmd", 1)  # both calls time out
        with mock.patch.object(runner.subprocess, "Popen", return_value=proc), \
                mock.patch.object(runner, "stop_group"):
            with self.assertRaises(subprocess.TimeoutExpired):
                runner.start_and_wait(["agent"], self.tmp.name, 1, None, None)
        proc.wait.assert_called()  # the killed agent is reaped even when the pipes stayed open

    def test_sigterm_handler_exits_zero(self):
        handlers = {}
        with mock.patch.object(cli.signal, "signal", side_effect=lambda sig, fn: handlers.__setitem__(sig, fn)), \
                mock.patch.object(cli, "dispatch"), \
                mock.patch.dict(os.environ, {"NEXTRUNNER_DB": self.db_path}):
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


class DispatchedRunTest(Base):
    """Inside a run the dispatcher started, the board refuses what is a person's call."""

    def setUp(self):
        super().setUp()
        self.folder = Path(self.tmp.name) / "work"
        self.folder.mkdir()
        self.task = board.add(self.conn, "the running task", to="alpha", cwd=str(self.folder), edit=True)
        patcher = mock.patch.dict(os.environ, {"NEXTRUNNER_DB": self.db_path, dispatcher.RUN_VAR: self.task})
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
        self.assertIn("waits for `nextrunner ok`", err)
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
        patcher = mock.patch.dict(os.environ, {"NEXTRUNNER_DB": self.db_path, "NEXTRUNNER_AGENTS": str(agents_file)})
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


class NewTaskRulesTest(Base):
    """board.check_new_task: the rules both front ends share, and the folder stored expanded and absolute."""

    def cli(self, *args):
        with mock.patch.dict(os.environ, {"NEXTRUNNER_DB": self.db_path}), \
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
        patcher = mock.patch.dict(os.environ, {"NEXTRUNNER_DB": self.db_path, "NEXTRUNNER_AGENTS": str(self.path)})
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


class WatchTest(Base):
    def test_screen_flags_stale_and_expired_and_resting(self):
        quiet = board.add(self.conn, "quiet task", to="alpha")
        lively = board.add(self.conn, "lively task", to="beta")
        lost = board.add(self.conn, "agent died", to="gamma")
        waiting = board.add(self.conn, "not started")
        board.claim(self.conn, quiet, "alpha", ttl=3600)
        board.claim(self.conn, lively, "beta", ttl=3600)
        board.claim(self.conn, lost, "gamma", ttl=0.01)
        # The quiet task's last event was 20 minutes ago.
        self.conn.execute("UPDATE events SET at = at - 1200 WHERE task_id = ?", (quiet,))
        routing.set_down(self.conn, "delta", 30, "You've hit your usage limit")
        time.sleep(0.05)
        screen = view.render_status(self.conn, stale_min=15, width=200)
        line = {t: next(l for l in screen.splitlines() if l.startswith(t)) for t in (quiet, lively, lost, waiting)}
        self.assertIn("STALE", line[quiet])
        self.assertIn("running", line[lively])
        self.assertIn("left", line[lively])
        self.assertIn("expired", line[lost])
        self.assertIn("ready", line[waiting])
        self.assertIn("resting: delta", screen)
        self.assertIn("1 stale, 1 running, 1 expired, 1 ready", screen)

    def test_done_tasks_show_for_an_hour(self):
        recent, old = board.add(self.conn, "recent"), board.add(self.conn, "old")
        for t in (recent, old):
            board.claim(self.conn, t, "alpha")
            board.done(self.conn, t, "alpha", "ok")
        self.conn.execute("UPDATE tasks SET updated_at = updated_at - 7200 WHERE id = ?", (old,))
        screen = view.render_status(self.conn, width=200)
        self.assertIn(recent, screen.split("latest:")[0])
        self.assertNotIn(old, screen.split("latest:")[0])

    def test_status_prints_the_board(self):
        board.add(self.conn, "a task")
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"NEXTRUNNER_DB": self.db_path}), contextlib.redirect_stdout(out):
            cli.main(["status"])
        self.assertIn("1 ready", out.getvalue())


class TaskIdTest(Base):
    def test_format(self):
        task_id = board.new_task_id(board.ID_EPOCH + 36 ** 3)
        self.assertRegex(task_id, r"^t_[0-9a-z]{10}$")
        self.assertEqual(task_id[2:8], "001000")

    def test_ids_sort_by_creation_time(self):
        times = [board.ID_EPOCH + s for s in (0, 1, 35, 36, 3600, 86400 * 365, 36 ** 6 - 1)]
        ids = [board.new_task_id(t) for t in times]
        self.assertEqual([i[:8] for i in ids], sorted(i[:8] for i in ids))

    def test_a_clash_draws_new_random_digits(self):
        first = board.add(self.conn, "first")
        # The first draw repeats the existing ID; the retry draws a fresh one.
        with mock.patch.object(board, "new_task_id", side_effect=[first, "t_retried000"]):
            second = board.add(self.conn, "second")
        self.assertEqual(second, "t_retried000")
        self.assertEqual(db.get(self.conn, first)["title"], "first")
        self.assertEqual(self.kinds(second), [("human", "created")])

    def test_gives_up_after_five_clashes(self):
        first = board.add(self.conn, "first")
        with mock.patch.object(board, "new_task_id", return_value=first):
            with self.assertRaises(sqlite3.IntegrityError):
                board.add(self.conn, "never fits")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 1)

    def test_old_style_ids_still_work(self):
        self.conn.execute("INSERT INTO tasks (id, title, created_by, created_at, updated_at) "
                          "VALUES ('t_32d225ac', 'old', 'human', 0, 0)")
        self.assertTrue(board.claim(self.conn, "t_32d225ac", "alpha"))


class ColumnsTest(Base):
    def test_old_and_new_ids_line_up(self):
        self.conn.execute("INSERT INTO tasks (id, title, created_by, created_at, updated_at) "
                          "VALUES ('t_32d225ac', 'old', 'human', ?, ?)", (db.now(), db.now()))
        self.conn.execute("INSERT INTO events (task_id, at, agent, kind) VALUES ('t_32d225ac', ?, 'human', 'created')",
                          (db.now(),))
        board.add(self.conn, "new")
        rows = [l for l in view.render_status(self.conn, width=200).splitlines() if l.startswith("t_")]
        self.assertEqual(len({row.index("ready") for row in rows}), 1)
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"NEXTRUNNER_DB": self.db_path}), contextlib.redirect_stdout(out):
            cli.main(["list"])
        self.assertEqual(len({row.index("ready") for row in out.getvalue().splitlines()}), 1)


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


class IdClashTest(Base):
    def test_other_integrity_errors_are_not_retried(self):
        with mock.patch.object(board, "new_task_id", wraps=board.new_task_id) as draw:
            with self.assertRaises(sqlite3.IntegrityError):
                board.add(self.conn, None)  # title is NOT NULL: not an ID clash, so no second draw
        self.assertEqual(draw.call_count, 1)


class AgentsCommandTest(Base):
    def test_shows_parallel_per_agent(self):
        path = Path(self.tmp.name) / "agents.json"
        path.write_text('{"alpha": {"cmd": ["x"], "cmd_edit": ["x"], "parallel": 3}, "beta": {"cmd": ["x"]}}')
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"NEXTRUNNER_DB": self.db_path, "NEXTRUNNER_AGENTS": str(path)}), \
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
        with mock.patch.dict(os.environ, {"NEXTRUNNER_DB": self.db_path, "NEXTRUNNER_AGENTS": str(path)}), \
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
        self.env = {"NEXTRUNNER_DB": self.db_path, "NEXTRUNNER_AGENTS": str(self.agents_file)}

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
        env = mock.patch.dict(os.environ, {"NEXTRUNNER_DB": self.db_path})
        with env, contextlib.redirect_stdout(io.StringIO()) as out:
            cli.main(list(args))
        return out.getvalue()

    def refused(self, *args):
        with self.assertRaises(SystemExit) as stop, contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.dict(os.environ, {"NEXTRUNNER_DB": self.db_path}):
            cli.main(list(args))
        return str(stop.exception)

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
        with mock.patch.dict(os.environ, {"NEXTRUNNER_AGENTS": str(path)}):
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
            with mock.patch.dict(os.environ, {"NEXTRUNNER_DB": self.db_path}), contextlib.redirect_stderr(io.StringIO()):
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
        with mock.patch.dict(os.environ, {"NEXTRUNNER_DB": self.db_path}), contextlib.redirect_stdout(out):
            cli.main(["add", "follow-up", "--follow", first, "--strict"])
        task = db.get(self.conn, out.getvalue().strip())
        self.assertEqual((task["assignee"], task["strict"], task["follows"]), ("alpha", 1, first))


class ViewHelpersTest(Base):
    def test_level_of(self):
        read = board.add(self.conn, "read it")
        edit = board.add(self.conn, "edit it", edit=True, cwd=self.tmp.name)
        commit = board.add(self.conn, "commit it", commit=True, cwd=self.tmp.name)
        self.assertEqual([view.level_of(db.get(self.conn, t)) for t in (read, edit, commit)],
                         ["read", "edit", "commit"])

    def test_holder_and_row_rules_on_a_done_task(self):
        t = board.add(self.conn, "finished work", to="beta")
        board.claim(self.conn, t, "alpha", ttl=600, steal=True)
        running = dict(db.get(self.conn, t), last_at=db.now())
        self.assertEqual((view.holder_of(running), view.for_whom(running)), ("alpha", "alpha"))
        board.done(self.conn, t, "alpha", "all done")
        done = dict(db.get(self.conn, t), last_at=db.now())
        # A done task keeps its claim holder: compare names it, but rows and list still name the assignee.
        self.assertEqual((view.holder_of(done), view.for_whom(done)), ("alpha", "beta"))
        self.assertEqual(view.row_cells(done, "done", db.now())[0], "beta")
        self.assertIn(f"{t}  alpha  done", view.render_compare([db.get(self.conn, t)]))
        free = db.get(self.conn, board.add(self.conn, "for anyone"))
        self.assertEqual((view.holder_of(free), view.for_whom(free)), ("anyone", "anyone"))
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"NEXTRUNNER_DB": self.db_path}), contextlib.redirect_stdout(out):
            cli.main(["list", "--all"])
        line = next(l for l in out.getvalue().splitlines() if l.startswith(t)).split()
        self.assertEqual(line[1:3], ["done", "beta"])

    def test_event_text_blanks_only_done(self):
        t = board.add(self.conn, "a task")
        board.claim(self.conn, t, "alpha")
        board.note(self.conn, t, "alpha", "halfway there")
        board.done(self.conn, t, "alpha", "the result")
        by_kind = {e["kind"]: e for e in self.conn.execute("SELECT * FROM events WHERE task_id = ?", (t,))}
        self.assertEqual(view.event_text(by_kind["done"]), "")
        self.assertEqual(view.event_text(by_kind["note"]), "halfway there")

    def test_render_task_returns_text_and_prints_nothing(self):
        t = board.add(self.conn, "finished work", body="the brief", to="beta")
        board.claim(self.conn, t, "alpha", ttl=600, steal=True)
        board.done(self.conn, t, "alpha", "all done")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            text = view.render_task(self.conn, db.get(self.conn, t))
        self.assertEqual(out.getvalue(), "")
        self.assertIn(f"{t}  finished work", text)
        self.assertIn("status:   done", text)
        self.assertIn("for:      beta", text)
        self.assertIn("Result:\nall done", text)
        done_line = next(l for l in text.splitlines() if "alpha" in l and "done" in l)
        self.assertEqual(done_line.split()[-1], "done")  # the result is shown above, not repeated here
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"NEXTRUNNER_DB": self.db_path}), contextlib.redirect_stdout(out):
            cli.main(["show", t])
        self.assertEqual(out.getvalue(), text + "\n")


class UiHelpersTest(Base):
    def test_add_form_levels_and_checks(self):
        t, msg = forms.add_from_answers(self.conn, {"title": "read it", "to": "alpha", "level": "r"})
        self.assertEqual((msg, db.get(self.conn, t)["edit"]), (f"added {t}", 0))
        t, _ = forms.add_from_answers(self.conn, {"title": "commit it", "level": "c", "cwd": self.tmp.name})
        task = db.get(self.conn, t)
        self.assertEqual((task["edit"], task["commit_changes"], task["cwd"]), (1, 1, self.tmp.name))
        self.assertEqual(forms.add_from_answers(self.conn, {"title": ""}), (None, "cancelled: no title"))
        self.assertIn("level must be", forms.add_from_answers(self.conn, {"title": "x", "level": "z"})[1])
        self.assertIn("strict needs", forms.add_from_answers(self.conn, {"title": "x", "strict": True})[1])
        self.assertIn("no folder", forms.add_from_answers(self.conn, {"title": "x", "cwd": "/no/such/dir"})[1])

    def test_follow_up_form_keeps_agent(self):
        first = board.add(self.conn, "first", to="alpha")
        t, _ = forms.add_from_answers(self.conn, {"title": "next", "strict": True}, follows=first)
        task = db.get(self.conn, t)
        self.assertEqual((task["assignee"], task["strict"], task["follows"]), ("alpha", 1, first))

    def test_agent_line_counts_running_tasks(self):
        t = board.add(self.conn, "busy", to="alpha")
        board.claim(self.conn, t, "alpha", ttl=600)
        routing.set_down(self.conn, "beta", 30)
        _, rows, _ = view.board_view(self.conn)
        status = view.agent_status(self.conn, {"alpha": {"parallel": 2}, "beta": {}}, rows)
        self.assertEqual([(a["name"], a["up"], a["running"], a["parallel"]) for a in status],
                         [("alpha", True, 1, 2), ("beta", False, 0, 1)])

    def test_latest_events_limit_and_total(self):
        t = board.add(self.conn, "noisy", to="alpha")
        for i in range(5):
            board.note(self.conn, t, "alpha", f"note {i}")
        rows, total = view.latest_events(self.conn, t, limit=2)
        self.assertEqual((len(rows), total), (2, 6))  # created + 5 notes
        self.assertEqual([e["text"] for e in rows], ["note 4", "note 3"])  # newest first
        rows, total = view.latest_events(self.conn, t)
        self.assertEqual((len(rows), total), (6, 6))  # limit=None takes all

    def test_ui_refuses_without_a_terminal(self):
        with mock.patch.dict(os.environ, {"NEXTRUNNER_DB": self.db_path}), self.assertRaises(SystemExit):
            cli.main(["ui"])


class FinalNewlineTest(unittest.TestCase):
    """Every source file ends with a newline, so diffs stay clean."""

    def test_every_source_file_ends_with_a_newline(self):
        src = Path(__file__).resolve().parents[1] / "src" / "nextrunner"
        files = sorted(src.glob("*.py"))
        self.assertTrue(files)
        for path in files:
            with self.subTest(file=path.name):
                self.assertTrue(path.read_bytes().endswith(b"\n"), "missing final newline")
