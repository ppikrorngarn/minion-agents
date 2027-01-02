"""The board itself: tasks, claims, tokens, cancel, delete, hold, IDs and schema upgrades."""
import contextlib
import io
import multiprocessing
import os
import sqlite3
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from minion_agents import board, cli, db, forms, routing, view
from tests.support import OK, Base


def racer(db_path, name, ids, barrier, results):
    conn = db.connect(db_path)
    won, slowest = 0, 0.0
    for task_id in ids:
        barrier.wait()  # all racers go for the same task at the same moment
        t = time.perf_counter()
        won += bool(board.claim(conn, task_id, name))
        slowest = max(slowest, time.perf_counter() - t)
    results.put((name, won, slowest))


RACERS, ROUNDS = 3, 1000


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

    def test_a_claim_needs_an_end(self):
        t = board.add(self.conn, "x")
        for ttl in (float("nan"), float("inf"), 0, -5, 1e19):
            with self.subTest(ttl=ttl), self.assertRaises(ValueError):
                board.claim(self.conn, t, "alpha", ttl=ttl)
        token = board.claim(self.conn, t, "alpha")
        with self.assertRaises(ValueError):
            board.beat(self.conn, t, "alpha", ttl=float("nan"), token=token)
        with self.assertRaises(ValueError):
            board.beat(self.conn, t, "alpha", ttl=-5, token=token)
        self.assertGreater(board.get(self.conn, t)["claim_expires"], 0)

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


class CancelTest(Base):
    """minion-agents cancel takes a task off the board; reopen brings it back."""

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
                self.assertTrue(board.cancel(self.conn, t, by="you", reason="changed my mind"))
                task = db.get(self.conn, t)
                self.assertEqual((task["status"], task["claimed_by"], task["held"]), ("cancelled", None, 0))
                self.assertEqual(view.shown_status(task), "cancelled")
                self.assertIn(("you", "cancelled"), self.kinds(t))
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
        env = mock.patch.dict(os.environ, {"MINION_AGENTS_DB": self.db_path})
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
            cli.main(["cancel", kept, "--reason", "nah", "--by", "you"])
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


class DeleteTest(Base):
    """minion-agents delete removes tasks for good: the row, its events and its run logs."""

    def runs(self, task_id):
        folder = Path(self.tmp.name) / "runs" / task_id
        folder.mkdir(parents=True)
        (folder / "1-alpha.log").write_text("trace")
        return folder

    def test_delete_removes_the_task_its_events_and_its_run_logs(self):
        gone, kept = board.add(self.conn, "gone"), board.add(self.conn, "kept")
        board.note(self.conn, gone, "alpha", "a checkpoint")
        logs, other_logs = self.runs(gone), self.runs(kept)
        self.assertEqual(board.delete(self.conn, [gone]), ([gone], {}))
        self.assertIsNone(db.get(self.conn, gone))
        self.assertEqual(self.kinds(gone), [])
        self.assertFalse(logs.exists())
        self.assertEqual(self.status(kept), "ready")
        self.assertTrue(other_logs.exists())

    def test_a_running_task_stays_and_one_whose_run_died_may_go(self):
        running = board.add(self.conn, "running")
        board.claim(self.conn, running, "alpha", ttl=600)
        died = board.add(self.conn, "died")
        board.claim(self.conn, died, "alpha", ttl=0.01)
        time.sleep(0.05)
        gone, keep = board.delete(self.conn, [running, died, "t_nope"])
        self.assertEqual(gone, [died])
        self.assertEqual(keep, {running: "running (alpha)", "t_nope": "no such task"})
        self.assertEqual(self.status(running), "running")

    def test_a_followed_task_stays_unless_the_whole_chain_goes(self):
        first = board.add(self.conn, "first", to="alpha")
        second = board.add(self.conn, "second", follows=first)
        third = board.add(self.conn, "third", follows=second)
        self.assertEqual(board.plan_delete(self.conn, [first]), ([], {first: f"{second} follows it"}))
        # first and second, but not third: second stays for third, and so first stays for second
        gone, keep = board.plan_delete(self.conn, [first, second])
        self.assertEqual(gone, [])
        self.assertEqual(set(keep), {first, second})
        self.assertEqual(board.delete(self.conn, [third, first, second])[0], [third, first, second])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM tasks").fetchone()[0], 0)

    def test_the_plan_is_made_again_when_it_deletes(self):
        t = board.add(self.conn, "claimed while you were asked")
        self.assertEqual(board.plan_delete(self.conn, [t]), ([t], {}))
        board.claim(self.conn, t, "alpha", ttl=600)
        self.assertEqual(board.delete(self.conn, [t]), ([], {t: "running (alpha)"}))
        self.assertEqual(self.status(t), "running")

    def test_run_logs_that_cannot_be_removed_are_reported(self):
        t = board.add(self.conn, "odd logs")
        runs = Path(self.tmp.name) / "runs"
        runs.mkdir()
        (runs / t).write_text("a file where the folder should be")
        warnings = []
        self.assertEqual(board.delete(self.conn, [t], warn=warnings.append), ([t], {}))
        self.assertIsNone(db.get(self.conn, t))  # the task goes either way
        self.assertEqual(len(warnings), 1)
        self.assertIn(f"run logs of {t} not removed", warnings[0])
        self.assertIsNone(board.remove_run_logs(Path(self.tmp.name), "t_never_ran"))  # no folder is fine

    def test_no_event_is_written_for_a_task_that_is_gone(self):
        t = board.add(self.conn, "gone")
        board.delete(self.conn, [t])
        with db.tx(self.conn):
            self.assertFalse(db.log(self.conn, t, "alpha", "note", "too late"))
        self.assertFalse(board.note(self.conn, t, "alpha", "too late"))
        self.assertEqual(self.kinds(t), [])

    def test_the_ui_form_cancels_a_follow_up_whose_earlier_task_vanished(self):
        earlier = board.add(self.conn, "earlier")
        real = forms.check_new_task

        def check_then_delete(conn, *args):
            folder = real(conn, *args)
            board.delete(conn, [earlier])
            return folder

        with mock.patch.object(forms, "check_new_task", check_then_delete):
            task_id, message = forms.add_from_answers(self.conn, {"title": "follow-up"}, follows=earlier)
        self.assertIsNone(task_id)
        self.assertEqual(message, f"cancelled: no task {earlier}")

    def test_pick_finished_all_and_before(self):
        ready = board.add(self.conn, "ready")
        done = board.add(self.conn, "done")
        board.claim(self.conn, done, "alpha"); board.done(self.conn, done, "alpha", "ok")
        cancelled = board.add(self.conn, "cancelled")
        board.cancel(self.conn, cancelled)
        self.conn.execute("UPDATE tasks SET updated_at = updated_at - 86400 WHERE id = ?", (done,))
        self.assertEqual(board.pick_for_delete(self.conn), [done, cancelled])
        self.assertEqual(board.pick_for_delete(self.conn, everything=True), [ready, done, cancelled])
        self.assertEqual(board.pick_for_delete(self.conn, before=time.time() - 3600), [done])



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

    def test_a_board_made_before_after_gains_the_deps_table(self):
        path = Path(self.tmp.name) / "old.db"
        old = sqlite3.connect(path)
        old.executescript(db.SCHEMA.replace(db.DEPS_TABLE, "").replace(db.CHECKS_TABLE, ""))
        old.execute("INSERT INTO tasks (id, title, created_by, created_at, updated_at) "
                    "VALUES ('t_old1', 'kept', 'human', 1, 1)")
        old.execute("PRAGMA user_version = 8")
        old.commit()
        self.assertFalse(old.execute("SELECT 1 FROM sqlite_master WHERE name = 'task_deps'").fetchone())
        old.close()
        conn = db.connect(str(path))
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
        late = board.add(conn, "late", after=["t_old1"])
        self.assertIsNone(board.claim(conn, late, "alpha"))
        self.assertEqual(db.get(conn, "t_old1")["title"], "kept")

    def test_a_board_made_before_until_gains_the_checks_table(self):
        path = Path(self.tmp.name) / "old.db"
        old = sqlite3.connect(path)
        old.executescript(db.SCHEMA.replace(db.CHECKS_TABLE, ""))
        old.execute("PRAGMA user_version = 9")
        old.commit()
        self.assertFalse(old.execute("SELECT 1 FROM sqlite_master WHERE name = 'task_checks'").fetchone())
        old.close()
        conn = db.connect(str(path))
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
        late = board.add(conn, "late", until=["true"])
        self.assertIsNone(board.claim(conn, late, "alpha"))

    def test_a_board_from_0_7_0_gains_everything_added_since(self):
        path = Path(self.tmp.name) / "old.db"
        old = sqlite3.connect(path)
        schema = db.SCHEMA.replace(db.DEPS_TABLE, "").replace(db.CHECKS_TABLE, "").replace("    model         TEXT,\n", "")
        old.executescript(schema)
        old.execute("INSERT INTO tasks (id, title, created_by, created_at, updated_at) VALUES ('t_old1', 'kept', 'human', 1, 1)")
        old.execute("PRAGMA user_version = 7")
        old.commit()
        self.assertNotIn("model", {c[1] for c in old.execute("PRAGMA table_info(tasks)")})
        old.close()
        conn = db.connect(str(path))
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
        late = board.add(conn, "late", to="alpha", model="m", after=["t_old1"], until=["true"])
        self.assertIsNone(board.claim(conn, late, "alpha"))
        self.assertEqual(db.get(conn, "t_old1")["title"], "kept")

    def test_a_checks_table_made_before_the_lease_gains_it(self):
        path = Path(self.tmp.name) / "old.db"
        old = sqlite3.connect(path)
        old.executescript(db.SCHEMA.replace("    lease_until REAL,\n", ""))
        old.execute("PRAGMA user_version = 10")
        old.commit()
        self.assertNotIn("lease_until", {c[1] for c in old.execute("PRAGMA table_info(task_checks)")})
        old.close()
        conn = db.connect(str(path))
        self.addCleanup(conn.close)
        self.assertIn("lease_until", {c["name"] for c in conn.execute("PRAGMA table_info(task_checks)")})

    def test_a_board_made_before_loops_said_who_they_start_gains_the_table(self):
        path = Path(self.tmp.name) / "old.db"
        old = sqlite3.connect(path)
        old.executescript(db.SCHEMA.replace(db.LOOPS_TABLE, ""))
        old.execute("PRAGMA user_version = 11")
        old.commit()
        old.close()
        conn = db.connect(str(path))
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("SELECT count(*) FROM loops").fetchone()[0], 0)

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


class NewBoardTest(Base):
    """Several programs may open a board that does not exist yet at the same moment: the dispatchers at login."""

    def test_an_opener_waits_for_the_one_that_is_making_the_board(self):
        path = Path(self.tmp.name) / "new.db"
        maker = sqlite3.connect(path, isolation_level=None)
        self.addCleanup(maker.close)
        maker.execute("BEGIN IMMEDIATE")  # what another program holds while it makes the tables
        opened, tried = [], threading.Event()
        real_sleep = time.sleep

        def sleep(seconds):  # the opener found the board locked and is about to try again
            tried.set()
            real_sleep(seconds)

        def opener():
            try:
                conn = db.connect(path)
                opened.append(conn.execute("PRAGMA user_version").fetchone()[0])
                conn.close()
            except sqlite3.Error as err:
                opened.append(err)

        thread = threading.Thread(target=opener)
        with mock.patch.object(db.time, "sleep", sleep):
            thread.start()
            waited = tried.wait(30)
            maker.execute("COMMIT")
            thread.join(30)
        self.assertEqual(opened, [db.SCHEMA_VERSION])  # not "database is locked"
        self.assertTrue(waited)

    def test_a_board_an_older_version_left_half_made_is_completed(self):
        statements = [s for s in db.SCHEMA.split(";") if s.strip()]
        for made in range(1, len(statements)):
            path = Path(self.tmp.name) / f"half{made}.db"
            old = sqlite3.connect(path)
            for statement in statements[:made]:
                old.execute(statement)
            old.close()
            with self.subTest(made=made):
                conn = db.connect(path)
                self.addCleanup(conn.close)
                t = board.add(conn, "x")
                routing.set_down(conn, "alpha", 5)
                self.assertEqual([e["kind"] for e in conn.execute("SELECT kind FROM events WHERE task_id = ?", (t,))], ["created"])
                self.assertFalse(routing.is_up(conn, "alpha"))

    def test_a_board_an_older_version_begins_at_the_same_moment_is_completed(self):
        path, real = Path(self.tmp.name) / "both.db", db.create

        def create(conn):  # the older version makes its first table after this one found no board
            old = sqlite3.connect(path)
            old.execute(db.TASKS_TABLE)
            old.close()
            real(conn)

        with mock.patch.object(db, "create", create):
            conn = db.connect(path)
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
        self.assertIsNotNone(board.claim(conn, board.add(conn, "x"), "alpha"))

    def test_a_new_board_is_never_seen_half_made(self):
        path = Path(self.tmp.name) / "new.db"
        real, seen = sqlite3.connect, []

        def connect(*args, **kw):
            conn = real(*args, **kw)

            def look(statement):  # what another opener finds while the events table is being made
                if statement.lstrip().startswith("CREATE TABLE") and "events" in statement:
                    other = real(path)
                    seen.append([row[0] for row in other.execute("SELECT name FROM sqlite_master WHERE type = 'table'")])
                    other.close()

            if kw.get("factory") is db.Board:
                conn.set_trace_callback(look)
            return conn

        with mock.patch.object(db.sqlite3, "connect", connect):
            db.connect(path).close()
        self.assertEqual(seen, [[]])  # no tasks table without the rest: an opener would take it for an old board

class AfterTest(Base):
    """`after`: a task stays unclaimable until every task it names is done."""

    def test_a_waiting_task_cannot_be_claimed_until_its_dependencies_are_done(self):
        first = board.add(self.conn, "first")
        second = board.add(self.conn, "second")
        late = board.add(self.conn, "late", after=[first, second])
        self.assertIsNone(board.claim(self.conn, late, "alpha"))
        self.assertIsNone(board.claim(self.conn, late, "alpha", steal=True))
        self.assertEqual(board.claim_next(self.conn, "alpha")[0], first)
        board.done(self.conn, first, "alpha", "ok")
        self.assertIsNone(board.claim(self.conn, late, "alpha"))  # second is still open
        board.claim(self.conn, second, "alpha")
        board.done(self.conn, second, "alpha", "ok")
        self.assertTrue(board.claim(self.conn, late, "alpha"))

    def test_next_skips_a_waiting_task_for_a_later_free_one(self):
        first = board.add(self.conn, "first", to="beta")
        board.add(self.conn, "waits", after=[first])
        free = board.add(self.conn, "free")
        self.assertEqual(board.claim_next(self.conn, "alpha")[0], free)
        self.assertIsNone(board.claim_next(self.conn, "alpha"))

    def test_a_dependency_must_exist_and_not_be_cancelled(self):
        with self.assertRaisesRegex(ValueError, "no task t_nope"):
            board.add(self.conn, "x", after=["t_nope"])
        gone = board.add(self.conn, "gone")
        board.cancel(self.conn, gone)
        with self.assertRaisesRegex(ValueError, f"{gone} is cancelled"):
            board.add(self.conn, "x", after=[gone])
        with self.assertRaisesRegex(ValueError, "cancelled"):
            board.check_new_task(self.conn, after=[gone])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 1)

    def test_a_blocked_or_done_dependency_is_accepted(self):
        blocked = board.add(self.conn, "blocked")
        self.conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = ?", (blocked,))
        done = board.add(self.conn, "done")
        self.conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (done,))
        late = board.add(self.conn, "late", after=[blocked, done, done])
        self.assertEqual(board.waiting_on(self.conn, late), [(blocked, "blocked")])

    def test_a_dependency_that_is_cancelled_later_leaves_the_task_waiting_and_shown(self):
        first = board.add(self.conn, "first")
        late = board.add(self.conn, "late", after=[first])
        board.cancel(self.conn, first)
        self.assertIsNone(board.claim(self.conn, late, "alpha"))
        self.assertEqual(view.shown_status(db.get(self.conn, late)), "waiting")
        self.assertIn(f"waiting:  on {first} (cancelled)", view.render_task(self.conn, db.get(self.conn, late)))
        board.reopen(self.conn, first)
        board.claim(self.conn, first, "alpha")
        board.done(self.conn, first, "alpha", "ok")
        self.assertTrue(board.claim(self.conn, late, "alpha"))

    def test_the_status_is_waiting_only_while_something_is_not_done(self):
        first = board.add(self.conn, "first")
        late = board.add(self.conn, "late", after=[first])
        held = board.add(self.conn, "held", after=[first], hold=True)
        self.assertEqual(view.shown_status(db.get(self.conn, late)), "waiting")
        self.assertEqual(view.shown_status(db.get(self.conn, held)), "held")
        self.assertEqual(view.shown_status(db.get(self.conn, first)), "ready")
        board.claim(self.conn, first, "alpha")
        board.done(self.conn, first, "alpha", "ok")
        self.assertEqual(view.shown_status(db.get(self.conn, late)), "ready")

    def test_hold_and_after_both_apply(self):
        first = board.add(self.conn, "first")
        late = board.add(self.conn, "late", after=[first], hold=True)
        board.claim(self.conn, first, "alpha")
        board.done(self.conn, first, "alpha", "ok")
        self.assertIsNone(board.claim(self.conn, late, "alpha"))  # still held
        board.approve(self.conn, late)
        self.assertTrue(board.claim(self.conn, late, "alpha"))

    def test_fan_out_takes_after_for_every_task(self):
        first = board.add(self.conn, "first")
        ids = board.fan_out(self.conn, "x", "brief", ["alpha", "beta"], after=[first])
        self.assertEqual([board.waiting_on(self.conn, t) for t in ids], [[(first, "ready")]] * 2)

    def test_a_task_that_is_waited_on_stays_unless_both_are_named(self):
        first = board.add(self.conn, "first")
        late = board.add(self.conn, "late", after=[first])
        self.assertEqual(board.plan_delete(self.conn, [first]), ([], {first: f"{late} waits on it"}))
        self.assertEqual(board.delete(self.conn, [late])[0], [late])  # the waiting one may go alone
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM task_deps").fetchone()[0], 0)
        late = board.add(self.conn, "late", after=[first])
        self.assertEqual(sorted(board.delete(self.conn, [first, late])[0]), sorted([first, late]))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM task_deps").fetchone()[0], 0)

    def test_the_created_event_names_what_it_waits_on(self):
        first = board.add(self.conn, "first")
        late = board.add(self.conn, "late", after=[first])
        text = self.conn.execute("SELECT text FROM events WHERE task_id = ? AND kind = 'created'", (late,)).fetchone()[0]
        self.assertIn(f"after {first}", text)


class UntilTest(Base):
    """`until`: a task stays unclaimable until each of its checks has passed; `ok` releases them by hand."""

    def test_a_task_with_a_pending_check_cannot_be_claimed(self):
        t = board.add(self.conn, "wait for the merge", until=["true"])
        self.assertIsNone(board.claim(self.conn, t, "alpha", steal=True))
        self.assertIsNone(board.claim_next(self.conn, "alpha"))
        self.assertEqual(view.shown_status(db.get(self.conn, t)), "waiting")
        self.conn.execute("UPDATE task_checks SET passed_at = 1 WHERE task_id = ?", (t,))
        self.assertTrue(board.claim(self.conn, t, "alpha"))

    def test_every_check_must_pass(self):
        t = board.add(self.conn, "x", until=["a", "b", "a"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM task_checks").fetchone()[0], 2)
        self.conn.execute("UPDATE task_checks SET passed_at = 1 WHERE cmd = 'a'")
        self.assertIsNone(board.claim(self.conn, t, "alpha"))

    def test_a_blank_check_is_refused(self):
        with self.assertRaisesRegex(ValueError, "needs a command"):
            board.add(self.conn, "x", until=["  "])
        with self.assertRaisesRegex(ValueError, "needs a command"):
            board.check_new_task(self.conn, until=[""])

    def test_ok_releases_pending_checks_by_hand(self):
        t = board.add(self.conn, "x", until=["false"])
        self.assertEqual(board.approve(self.conn, t), "checks")
        self.assertTrue(board.claim(self.conn, t, "alpha"))
        text = self.conn.execute("SELECT text FROM events WHERE kind = 'approved'").fetchone()[0]
        self.assertIn("1 check released by hand", text)
        plain = board.add(self.conn, "plain")
        self.assertFalse(board.approve(self.conn, plain))  # nothing held, nothing pending

    def test_ok_on_a_held_task_lifts_only_the_hold(self):
        t = board.add(self.conn, "deploy", until=["false"], hold=True)
        self.assertEqual(board.approve(self.conn, t), "hold")
        self.assertIsNone(board.claim(self.conn, t, "alpha"))  # approving the brief does not say the merge happened
        self.assertEqual(view.shown_status(db.get(self.conn, t)), "waiting")
        self.assertEqual(board.approve(self.conn, t), "checks")
        self.assertTrue(board.claim(self.conn, t, "alpha"))

    def test_show_prints_each_check_with_its_last_run(self):
        t = board.add(self.conn, "x", until=["glab mr view 1", "other"])
        self.conn.execute("UPDATE task_checks SET last_exit = 1, last_line = 'opened', last_run_at = ? WHERE cmd LIKE 'glab%'",
                          (time.time() - 180,))
        text = view.render_task(self.conn, db.get(self.conn, t))
        self.assertIn("until:    glab mr view 1 (exit 1, 3m ago): opened", text)
        self.assertIn("until:    other (not run yet)", text)
        self.assertIn("waiting:  on 2 checks", text)

    def test_delete_removes_the_checks(self):
        t = board.add(self.conn, "x", until=["a"])
        board.delete(self.conn, [t])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM task_checks").fetchone()[0], 0)

    def test_fan_out_takes_until_for_every_task(self):
        ids = board.fan_out(self.conn, "x", "brief", ["alpha", "beta"], until=["a"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM task_checks").fetchone()[0], 2)
        self.assertEqual([view.shown_status(db.get(self.conn, t)) for t in ids], ["waiting", "waiting"])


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
        self.assertTrue(board.approve(self.conn, t, by="you"))
        self.assertEqual(view.shown_status(db.get(self.conn, t)), "ready")
        approved = self.conn.execute("SELECT agent, text FROM events WHERE task_id = ? AND kind = 'approved'", (t,)).fetchone()
        self.assertEqual(approved["agent"], "you")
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
        env = mock.patch.dict(os.environ, {"MINION_AGENTS_DB": self.db_path})
        with env, contextlib.redirect_stdout(io.StringIO()) as out:
            cli.main(["add", "say it", "--hold"])
        t = out.getvalue().strip()
        self.assertEqual(view.shown_status(db.get(self.conn, t)), "held")
        with env, contextlib.redirect_stdout(io.StringIO()) as out:
            cli.main(["list"])
        self.assertIn("held", out.getvalue())
        with env, contextlib.redirect_stdout(io.StringIO()) as out:
            cli.main(["ok", t, "--by", "you"])
        self.assertIn(f"approved {t}", out.getvalue())
        with env, self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            cli.main(["ok", t])  # not held any more

    def test_status_explains_held(self):
        board.add(self.conn, "held one", hold=True)
        screen = view.render_status(self.conn, width=200)
        self.assertIn("1 held", screen)
        self.assertIn("minion-agents ok <id>", screen)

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


class IdClashTest(Base):
    def test_other_integrity_errors_are_not_retried(self):
        with mock.patch.object(board, "new_task_id", wraps=board.new_task_id) as draw:
            with self.assertRaises(sqlite3.IntegrityError):
                board.add(self.conn, None)  # title is NOT NULL: not an ID clash, so no second draw
        self.assertEqual(draw.call_count, 1)


class FinalNewlineTest(unittest.TestCase):
    """Every source file ends with a newline, so diffs stay clean."""

    def test_every_source_file_ends_with_a_newline(self):
        src = Path(__file__).resolve().parents[1] / "src" / "minion_agents"
        files = sorted(src.glob("*.py"))
        self.assertTrue(files)
        for path in files:
            with self.subTest(file=path.name):
                self.assertTrue(path.read_bytes().endswith(b"\n"), "missing final newline")


if __name__ == "__main__":
    unittest.main()
