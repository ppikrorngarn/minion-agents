"""A task that may change something runs only with an approval kept outside the board.

Every agent that may leave a note can write board.db, so nothing in that file can say that a person agreed.
Each test writes to the board the way such an agent could, and checks that nothing runs because of it.
"""
import contextlib
import io
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock
from minion_agents import approvals, board, cli, db, dispatcher, forms, view
from tests.support import BROKEN, PY, Base


class ApprovalsTest(Base):
    def setUp(self):
        super().setUp()
        self.dir = Path(self.tmp.name)
        self.ran = self.dir / "ran.txt"
        code = f"import sys; open(r'{self.ran}', 'a').write(sys.argv[1].splitlines()[0] + chr(10)); print('ok')"
        self.agent = {"cmd": [PY, "-c", "print('read only')"], "cmd_edit": [PY, "-c", code, "{prompt}"]}

    def edit(self, title="change it", **kw):
        return board.add(self.conn, title, kw.pop("body", "the text"), to="a", cwd=str(self.dir), edit=True, **kw)

    def run_pass(self, agent=None, **kw):
        self.said = []
        dispatcher.dispatch(self.conn, agents={"a": agent or self.agent}, timeout=30, say=self.said.append, **kw)

    def runs(self):
        return len(self.ran.read_text().splitlines()) if self.ran.exists() else 0

    def shown(self, task_id):
        return view.shown_status(db.get(self.conn, task_id))

    def write(self, sql, *params):
        self.conn.execute(sql, params)

    def no_writing(self):
        """What an agent that may not write next to the board runs into."""
        return mock.patch("minion_agents.paths.write_under", side_effect=PermissionError("not here"))

    def files(self):
        folder = self.dir / approvals.FOLDER
        return sorted(p.suffix for p in folder.iterdir()) if folder.exists() else []

    # what still works as before

    def test_an_edit_task_a_person_adds_runs_at_once(self):
        t = self.edit()
        self.run_pass()
        self.assertEqual((self.status(t), self.runs(), self.files()), ("done", 1, []))

    def test_a_held_task_runs_after_ok(self):
        t = self.edit(hold=True)
        self.run_pass()
        self.assertEqual((self.shown(t), self.runs()), ("held", 0))
        self.assertEqual(board.approve(self.conn, t), "hold")
        self.run_pass()
        self.assertEqual((self.status(t), self.runs()), ("done", 1))

    def test_a_failed_run_may_be_tried_again_without_asking(self):
        t = self.edit()
        self.run_pass({**self.agent, "cmd_edit": BROKEN["cmd"]})
        self.assertEqual(self.status(t), "blocked")
        board.reopen(self.conn, t)
        self.run_pass()
        self.assertEqual((self.status(t), self.runs()), ("done", 1))

    def test_reopen_lets_a_done_task_run_again(self):
        t = self.edit()
        self.run_pass()
        board.reopen(self.conn, t)
        self.run_pass()
        self.assertEqual((self.status(t), self.runs()), ("done", 2))

    def test_a_task_whose_dispatcher_died_can_be_taken_again(self):
        t = self.edit()
        self.assertTrue(board.claim(self.conn, t, "a", ttl=0.01))
        time.sleep(0.05)  # the claim has run out, also on Windows, whose clock ticks in ~15 ms
        self.run_pass()
        self.assertEqual((self.status(t), self.runs()), ("done", 1))

    def test_a_claim_by_hand_can_be_extended_released_and_finished(self):
        t = self.edit()
        token = board.claim(self.conn, t, "me", steal=True)
        self.assertTrue(board.beat(self.conn, t, "me", 60, token))
        self.assertTrue(board.release(self.conn, t, "me", token=token))
        token = board.claim(self.conn, t, "me", steal=True)
        self.assertTrue(board.done(self.conn, t, "me", "x", token))
        self.assertEqual(self.files(), [])

    def test_a_read_task_needs_no_file(self):
        with self.no_writing():
            t = board.add(self.conn, "look", to="a")
        self.run_pass()
        self.assertEqual((self.status(t), self.files()), ("done", []))

    def test_fan_out_and_follow_up_run(self):
        first, second = board.fan_out(self.conn, "x", "brief", ["a", "b"], cwd=str(self.dir), edit=True)
        self.run_pass()
        self.assertEqual((self.status(first), self.status(second)), ("done", "ready"))
        third = self.edit("more", follows=first)
        self.run_pass()
        self.assertEqual(self.status(third), "done")

    # what an agent writes to the board

    def test_clearing_a_hold_on_the_board_does_not_approve(self):
        t = self.edit(hold=True)
        self.write("UPDATE tasks SET held = 0 WHERE id = ?", t)
        self.write("INSERT INTO events (task_id, agent, kind, text, at) VALUES (?, 'human', 'approved', 'brief x', 1)", t)
        self.run_pass()
        self.assertEqual((self.runs(), self.shown(t)), (0, "held"))
        self.assertTrue([line for line in self.said if "held" in line], self.said)
        self.assertEqual(board.approve(self.conn, t), "hold")  # a person still can
        self.run_pass()
        self.assertEqual((self.runs(), self.status(t)), (1, "done"))

    def test_clearing_the_hold_of_a_read_task_does_not_approve(self):
        t = board.add(self.conn, "look", to="a", hold=True)
        self.write("UPDATE tasks SET held = 0 WHERE id = ?", t)
        self.run_pass()
        self.assertEqual(self.shown(t), "held")
        board.approve(self.conn, t)
        self.run_pass()
        self.assertEqual(self.status(t), "done")

    def test_an_edit_task_written_straight_to_the_board_is_held(self):
        for column in ("edit", "commit_changes"):
            t = board.add(self.conn, "look", to="a", cwd=str(self.dir))
            self.write(f"UPDATE tasks SET {column} = 1 WHERE id = ?", t)
            self.run_pass()
            self.assertEqual((self.runs(), self.shown(t)), (0, "held"))

    def test_changing_a_task_after_the_approval_takes_it_back(self):
        changes = {"title": "other", "body": "send something else", "cwd": "/", "assignee": "b", "strict": 1,
                   "commit_changes": 1, "follows": "t_x", "model": "big"}
        for column, value in changes.items():
            t = self.edit(hold=True)
            board.approve(self.conn, t)
            self.write(f"UPDATE tasks SET {column} = ? WHERE id = ?", value, t)
            dispatcher.dispatch(self.conn, agents={"a": self.agent, "b": self.agent}, timeout=30, say=lambda line: None)
            self.assertEqual((column, self.runs(), self.shown(t)), (column, 0, "held"))

    def test_an_approval_is_for_one_task(self):
        t = self.edit(hold=True)
        board.approve(self.conn, t)
        self.write("UPDATE tasks SET id = 't_other' WHERE id = ?", t)
        self.run_pass()
        self.assertEqual((self.runs(), self.shown("t_other")), (0, "held"))

    def test_a_finished_task_set_back_to_ready_does_not_run_twice(self):
        t = self.edit()
        self.run_pass()
        self.write("UPDATE tasks SET status = 'ready' WHERE id = ?", t)
        self.run_pass()
        self.assertEqual((self.runs(), self.shown(t)), (1, "held"))

    def test_a_running_task_set_back_to_ready_does_not_run_beside_itself(self):
        t = self.edit()
        self.assertTrue(board.claim(self.conn, t, "a", ttl=600))
        self.write("UPDATE tasks SET status = 'ready', claim_expires = NULL WHERE id = ?", t)
        self.run_pass()
        self.assertEqual((self.runs(), self.shown(t)), (0, "held"))

    def test_a_cancelled_or_blocked_task_set_back_to_ready_does_not_run(self):
        cancelled, blocked = self.edit(), self.edit("other")
        board.cancel(self.conn, cancelled)
        self.write("UPDATE tasks SET status = 'cancelled' WHERE id = ?", cancelled)
        self.run_pass({**self.agent, "cmd_edit": BROKEN["cmd"]})
        self.assertEqual(self.status(blocked), "blocked")
        self.write("UPDATE tasks SET status = 'ready'")
        self.write("DELETE FROM events")  # forget that the agent failed it
        self.run_pass()
        self.assertEqual((self.runs(), self.shown(cancelled), self.shown(blocked)), (0, "held", "held"))

    def test_the_run_uses_the_text_that_was_approved(self):
        """The text is read once: a change between that and the claim is not what runs."""
        t = self.edit("approved text")
        real = dispatcher.claim

        def swap(conn, task_id, *a, **kw):
            conn.execute("UPDATE tasks SET title = 'swapped', body = 'swapped' WHERE id = ?", (task_id,))
            return real(conn, task_id, *a, **kw)
        with mock.patch("minion_agents.dispatcher.claim", side_effect=swap):
            self.run_pass({**self.agent, "cmd_edit": [PY, "-c", "import sys; print(sys.argv[1])", "{prompt}"]})
        prompt = db.get(self.conn, t)["result"]
        self.assertIn("approved text", prompt)
        self.assertNotIn("swapped", prompt)

    # who may approve

    def test_an_agent_that_may_not_write_the_file_gets_a_held_task(self):
        with self.no_writing():
            t = self.edit()
            answers = {"title": "x", "to": "a", "cwd": str(self.dir), "level": "e"}
            from_form, said = forms.add_from_answers(self.conn, answers)
        self.assertEqual((self.shown(t), self.shown(from_form)), ("held", "held"))
        self.assertIn("held", said)

    def test_ok_and_reopen_approve_nothing_where_the_file_cannot_be_written(self):
        t, finished = self.edit(hold=True), self.edit("other")
        self.run_pass()
        with self.no_writing():
            with self.assertRaises(OSError):
                board.approve(self.conn, t)
            board.reopen(self.conn, finished)
            with mock.patch.dict(os.environ, {"MINION_AGENTS_DB": self.db_path}), self.assertRaises(SystemExit) as stop:
                cli.main(["ok", t])
        self.assertIn("refused", str(stop.exception))
        self.assertEqual((self.shown(t), self.shown(finished)), ("held", "held"))

    def test_ok_is_refused_when_the_held_text_changed(self):
        t = self.edit(hold=True)
        self.write("UPDATE tasks SET body = 'something else' WHERE id = ?", t)
        with self.assertRaisesRegex(ValueError, "changed"):
            board.approve(self.conn, t)
        with mock.patch.dict(os.environ, {"MINION_AGENTS_DB": self.db_path}), self.assertRaises(SystemExit) as stop:
            cli.main(["ok", t])
        self.assertIn("changed", str(stop.exception))
        self.assertEqual(self.shown(t), "held")

    def test_the_command_line_says_when_a_task_was_held(self):
        with mock.patch.dict(os.environ, {"MINION_AGENTS_DB": self.db_path, "MINION_AGENTS_AGENTS": str(self.dir / "none.json")}), \
                self.no_writing(), contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            cli.main(["add", "x", "--edit", "--cwd", str(self.dir)])
        self.assertIn("held", err.getvalue())
        self.assertEqual(self.shown(out.getvalue().strip()), "held")

    def test_delete_forgets_the_approval(self):
        a, b = self.edit(), self.edit(hold=True)
        self.assertEqual(self.files(), [".held", ".ok"])
        board.delete(self.conn, [a, b])
        self.assertEqual(self.files(), [])

    @unittest.skipIf(sys.platform == "win32", "file modes")
    def test_the_files_are_private(self):
        self.edit()
        folder = self.dir / approvals.FOLDER
        self.assertEqual([oct(p.stat().st_mode & 0o777) for p in (folder, *folder.iterdir())], ["0o700", "0o600"])


if __name__ == "__main__":
    unittest.main()
