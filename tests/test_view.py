"""The plain-text views and the UI helpers."""
import contextlib
import io
import os
import time
import unittest
from unittest import mock
from minion_agents import board, cli, db, forms, routing, view
from tests.support import Base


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
        with mock.patch.dict(os.environ, {"MINION_AGENTS_DB": self.db_path}), contextlib.redirect_stdout(out):
            cli.main(["status"])
        self.assertIn("1 ready", out.getvalue())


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
        with mock.patch.dict(os.environ, {"MINION_AGENTS_DB": self.db_path}), contextlib.redirect_stdout(out):
            cli.main(["list"])
        self.assertEqual(len({row.index("ready") for row in out.getvalue().splitlines()}), 1)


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
        with mock.patch.dict(os.environ, {"MINION_AGENTS_DB": self.db_path}), contextlib.redirect_stdout(out):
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
        with mock.patch.dict(os.environ, {"MINION_AGENTS_DB": self.db_path}), contextlib.redirect_stdout(out):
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
        with mock.patch.dict(os.environ, {"MINION_AGENTS_DB": self.db_path}), self.assertRaises(SystemExit):
            cli.main(["ui"])


if __name__ == "__main__":
    unittest.main()
