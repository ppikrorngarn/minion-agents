"""The full-screen board, driven with Textual's test pilot (no terminal needed)."""
import asyncio
import contextlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from rich.console import Console
from textual.widgets import DataTable

from minion_agents import board, db, manage, routing, tui, view


def table_text(widget):
    """What a Static holding a Rich table shows, as plain text."""
    console = Console(width=200, file=io.StringIO(), record=True)
    console.print(widget.content)
    return console.export_text()


def markdown_text(widget):
    """What a Markdown widget shows, block by block, as plain text."""
    return "\n".join(str(block.content) for block in widget.children)


def text_of(widget):
    return str(getattr(widget, "content", None) or widget.render())


async def until(pilot, check, tries=60):
    """Pause until check() holds. A slow machine can need more than one pause for queued events."""
    for _ in range(tries):
        if check():
            return
        await pilot.pause(0.05)


class UiTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        home = Path(self.tmp.name)
        (home / "agents.json").write_text(json.dumps({"alpha": {"cmd": ["x"], "parallel": 2}, "beta": {"cmd": ["y"]}}))
        patcher = mock.patch.dict(os.environ, {"MINION_AGENTS_HOME": str(home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.conn = db.connect()
        self.addCleanup(self.conn.close)
        self.first = board.add(self.conn, "first [odd] title", "the brief", to="alpha", cwd=self.tmp.name)
        self.second = board.add(self.conn, "second", by="human")

    def app(self):
        return tui.BoardApp(self.conn, every=60)

    async def test_lists_open_tasks_and_a_summary(self):
        app = self.app()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            self.assertEqual(app.query_one(DataTable).row_count, 2)
            self.assertIn("2 ready", text_of(app.query_one("#chips")))
            self.assertIn("● alpha 0/2", text_of(app.query_one("#agents")))
            self.assertIn("first [odd] title", text_of(app.query_one("#d-head")))
            self.assertEqual(app.query_one("#d-body").source, "the brief")

    def test_counts_line_keeps_running_before_stale(self):
        board.claim(self.conn, self.first, "alpha", ttl=600)
        quiet = board.add(self.conn, "quiet", to="beta")
        board.claim(self.conn, quiet, "beta", ttl=600)
        self.conn.execute("UPDATE events SET at = at - 3600 WHERE task_id = ?", (quiet,))  # silent for an hour -> STALE
        _, rows, summary = view.board_view(self.conn)
        chips = tui.counts_line(rows, show_all=False).plain
        self.assertIn("1 running", chips)
        self.assertIn("1 stale", chips)
        self.assertLess(chips.index("running"), chips.index("stale"))
        self.assertTrue(summary.startswith("1 stale, 1 running"))  # the status summary keeps STALE first

    async def test_a_single_newline_in_the_brief_stays_a_line_break(self):
        task = board.add(self.conn, "lines", "step one\nstep two", to="alpha")
        app = self.app()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            for _ in range(5):  # select it as a person would, so no queued row event can show another task
                if app.selected == task:
                    break
                await pilot.press("down")
            await until(pilot, lambda: "step one\nstep two" in markdown_text(app.query_one("#d-body")))
            self.assertIn("step one\nstep two", markdown_text(app.query_one("#d-body")))

    async def test_the_full_screen_keeps_line_breaks_in_the_brief_and_the_result(self):
        task = board.add(self.conn, "lines", "step one\nstep two", to="alpha")
        self.conn.execute("UPDATE tasks SET result = ? WHERE id = ?", ("done one\ndone two", task))
        self.conn.commit()
        app = self.app()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            app.push_screen(tui.TextScreen(self.conn, task))
            await pilot.pause()
            self.assertIn("step one\nstep two", markdown_text(app.screen.query_one("#d-body")))
            self.assertIn("done one\ndone two", markdown_text(app.screen.query_one("#d-body2")))

    async def test_moving_changes_the_detail_pane(self):
        app = self.app()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            await pilot.press("down")
            await pilot.pause()
            self.assertEqual(app.selected, self.second)
            self.assertIn("second", text_of(app.query_one("#d-head")))

    async def test_j_and_k_move_like_the_arrows(self):
        app = self.app()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            await pilot.press("j")
            await pilot.pause()
            self.assertEqual(app.selected, self.second)
            await pilot.press("k")
            await pilot.pause()
            self.assertEqual(app.selected, self.first)

    async def test_enter_opens_the_task(self):
        app = self.app()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            self.assertIsInstance(app.screen, tui.TextScreen)
            self.assertIn("Events", text_of(app.screen.query_one("#d-events-label")))
            self.assertIn("first [odd] title", text_of(app.screen.query_one("#d-head")))
            await pilot.press("escape")
            await pilot.pause()
            self.assertNotIsInstance(app.screen, tui.TextScreen)
            await pilot.press("enter", "left")  # the left arrow goes back too
            await pilot.pause()
            self.assertNotIsInstance(app.screen, tui.TextScreen)

    async def test_the_task_view_shows_brief_result_and_every_event_in_colour(self):
        token = board.claim(self.conn, self.first, "alpha")
        for i in range(20):
            board.note(self.conn, self.first, "alpha", f"checkpoint {i}: " + "word " * 80)
        board.done(self.conn, self.first, "alpha", "## Done\n\n| a | b |\n|---|---|\n| 1 | 2 |", token)
        app = self.app()
        app.selected = self.first
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            side = app.query_one("#side")
            self.assertEqual(side.query_one("#d-body").source[:7], "## Done")  # beside the list: the result only
            self.assertFalse(side.query_one("#d-body2").display)
            self.assertIn("earlier", table_text(side.query_one("#d-events")))  # and only the latest events
            await pilot.press("enter")
            await pilot.pause()
            full = app.screen
            self.assertEqual(full.query_one("#d-body").source, "the brief")
            self.assertEqual(text_of(full.query_one("#d-label")), "Brief")
            self.assertTrue(full.query_one("#d-body2").source.startswith("## Done"))
            self.assertEqual(text_of(full.query_one("#d-label2")), "Result")
            events = table_text(full.query_one("#d-events"))
            self.assertIn("checkpoint 0:", events)  # all of them
            self.assertNotIn("earlier", events)
            self.assertEqual(events.count("word"), 20 * 80)  # not cut

    async def test_an_event_with_brackets_is_shown_as_written(self):
        # A str in the events table would be read as markup: [red] restyles the line, and [/tmp/out] ends the whole UI.
        board.note(self.conn, self.first, "bot[dev]", "rm: [/tmp/out]: No such file, see [red]logs[0][/red]")
        app = self.app()
        app.selected = self.first
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause()
            events = table_text(app.query_one("#side").query_one("#d-events"))
            self.assertIn("bot[dev]", events)
            self.assertIn("rm: [/tmp/out]: No such file, see [red]logs[0][/red]", events)

    async def test_the_task_view_keeps_up_with_a_running_task(self):
        app = self.app()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            self.assertNotIn("a late note", table_text(app.screen.query_one("#d-events")))
            board.note(self.conn, self.first, "alpha", "a late note")
            app.screen.refresh_task()
            await pilot.pause()
            self.assertIn("a late note", table_text(app.screen.query_one("#d-events")))

    async def test_q_quits_even_from_inside_a_task(self):
        app = self.app()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            self.assertIsInstance(app.screen, tui.TextScreen)
            with mock.patch.object(app, "exit") as leave:
                await pilot.press("q")
                await pilot.pause()
            leave.assert_called_once()
            self.assertIsInstance(app.screen, tui.TextScreen)  # q did not just go back

    async def test_add_a_task_with_the_form(self):
        app = self.app()
        async with app.run_test(size=(120, 50)) as pilot:
            await pilot.pause()
            await pilot.press("a")
            await pilot.pause()
            self.assertIsInstance(app.screen, tui.AddScreen)
            await pilot.press(*"write the report")
            await pilot.press("ctrl+s")
            await pilot.pause()
            added = [t for t in self.conn.execute("SELECT * FROM tasks") if t["title"] == "write the report"]
            self.assertEqual(len(added), 1)
            self.assertIsNone(added[0]["assignee"])
            self.assertEqual(added[0]["cwd"], os.getcwd())
            self.assertEqual(app.query_one(DataTable).row_count, 3)

    async def test_add_form_checkboxes_pass_booleans(self):
        app = self.app()
        async with app.run_test(size=(120, 50)) as pilot:
            await pilot.pause()
            await pilot.press("a")
            await pilot.pause()
            await pilot.press(*"held draft")
            await pilot.click("#hold")  # tick the checkbox; the form hands forms.py a real boolean
            await pilot.press("ctrl+s")
            await pilot.pause()
            added = [t for t in self.conn.execute("SELECT * FROM tasks") if t["title"] == "held draft"][0]
            self.assertEqual(added["held"], 1)

    async def test_an_empty_title_adds_nothing(self):
        app = self.app()
        async with app.run_test(size=(120, 50)) as pilot:
            await pilot.pause()
            await pilot.press("a")
            await pilot.pause()
            await pilot.press("ctrl+s")
            await pilot.pause()
            self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 2)

    async def test_follow_up_continues_the_selected_task(self):
        app = self.app()
        async with app.run_test(size=(120, 50)) as pilot:
            await pilot.pause()
            await pilot.press("f")
            await pilot.pause()
            await pilot.press(*"and then this")
            await pilot.press("ctrl+s")
            await pilot.pause()
            follow = [t for t in self.conn.execute("SELECT * FROM tasks") if t["title"] == "and then this"][0]
            self.assertEqual((follow["follows"], follow["assignee"], follow["strict"]), (self.first, "alpha", 1))
            self.assertEqual(follow["cwd"], self.tmp.name)

    async def test_a_follow_up_may_name_its_own_folder(self):
        # An edit follow-up to a task with no folder is refused unless the form gives one.
        self.conn.execute("UPDATE tasks SET cwd = NULL WHERE id = ?", (self.first,))
        self.conn.commit()
        own = os.path.realpath(self.tmp.name)
        for folder, added in (("", 0), (own, 1)):
            with self.subTest(folder=folder):
                app = self.app()
                async with app.run_test(size=(120, 50)) as pilot:
                    await pilot.pause()
                    await pilot.press("f")
                    await pilot.pause()
                    await pilot.press(*"now fix it")
                    app.screen.query_one("#level").value = "e"
                    app.screen.query_one("#cwd").value = folder
                    await pilot.press("ctrl+s")
                    await pilot.pause()
                rows = [t for t in self.conn.execute("SELECT * FROM tasks") if t["title"] == "now fix it"]
                self.assertEqual(len(rows), added)
        self.assertEqual((rows[0]["cwd"], rows[0]["edit"]), (own, 1))

    async def test_y_approves_a_held_task(self):
        held = board.add(self.conn, "held draft", hold=True)
        app = self.app()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            self.assertIn("1 held", text_of(app.query_one("#chips")))
            await pilot.press("down", "down")  # the held task is the newest, so it is last
            await pilot.pause()
            self.assertEqual(app.selected, held)
            await pilot.press("y")
            await pilot.pause()
            self.assertEqual(board.get(self.conn, held)["held"], 0)
            self.assertNotIn("held", text_of(app.query_one("#chips")))

    async def test_x_cancels_the_selected_task(self):
        app = self.app()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            self.assertEqual(app.selected, self.first)
            await pilot.press("x")
            await pilot.pause()
            self.assertEqual(board.get(self.conn, self.first)["status"], "cancelled")
            self.assertIn("1 cancelled", text_of(app.query_one("#chips")))
            await pilot.press("o")  # the row is still on the board for an hour, so o brings it back
            await pilot.pause()
            self.assertEqual(board.get(self.conn, self.first)["status"], "ready")

    async def test_shift_d_deletes_the_selected_task_after_yes(self):
        app = self.app()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            self.assertEqual(app.selected, self.first)
            await pilot.press("D")
            await pilot.pause()
            await pilot.press(*"no", "enter")  # anything but yes keeps it
            await pilot.pause()
            self.assertIsNotNone(board.get(self.conn, self.first))
            await pilot.press("D")
            await pilot.pause()
            await pilot.press(*"yes", "enter")
            await until(pilot, lambda: board.get(self.conn, self.first) is None)
            self.assertIsNone(board.get(self.conn, self.first))
            self.assertEqual(app.query_one(DataTable).row_count, 1)

    async def test_shift_d_leaves_a_running_task_alone(self):
        board.claim(self.conn, self.first, "alpha", ttl=600)
        app = self.app()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            app.selected = self.first
            await pilot.press("D")
            await pilot.pause()
            self.assertEqual(board.get(self.conn, self.first)["status"], "running")
            self.assertEqual(len(app.screen_stack), 1)  # no question was asked

    async def test_shift_d_keeps_a_task_another_task_follows(self):
        later = board.add(self.conn, "later", follows=self.first)
        app, toasts = self.app(), []
        app.notify = lambda message, **kw: toasts.append(message)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            app.selected = self.first
            await pilot.press("D")
            await pilot.pause()
            self.assertIsNotNone(board.get(self.conn, self.first))
            self.assertEqual(len(app.screen_stack), 1)  # refused before asking
            self.assertIn(f"{self.first} stays: {later} follows it", toasts)

    async def test_full_screen_view_survives_a_delete_from_elsewhere(self):
        app = self.app()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            await pilot.press("enter")  # open the first task full screen
            await pilot.pause()
            board.delete(self.conn, [self.first])  # as if `minion-agents delete` ran in another terminal
            app.screen.refresh_task()
            await pilot.pause()
            self.assertIn(f"{self.first} was deleted", text_of(app.screen.query_one("#d-head")))

    async def test_reopen_a_blocked_task(self):
        self.conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = ?", (self.first,))
        app = self.app()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            await pilot.press("o")
            await pilot.pause()
            self.assertEqual(board.get(self.conn, self.first)["status"], "ready")

    async def test_t_shows_old_finished_tasks(self):
        self.conn.execute("UPDATE tasks SET status = 'done', updated_at = updated_at - 7200 WHERE id = ?", (self.second,))
        app = self.app()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            self.assertEqual(app.query_one(DataTable).row_count, 1)
            await pilot.press("t")
            await pilot.pause()
            self.assertEqual(app.query_one(DataTable).row_count, 2)

    async def test_pause_and_resume_an_agent(self):
        app = self.app()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            await pilot.press("p")
            await pilot.pause()
            self.assertIsInstance(app.screen, tui.PauseScreen)
            await pilot.click("#pause-btn")
            await pilot.pause()
            self.assertFalse(routing.is_up(self.conn, "alpha"))
            self.assertIn("◌ alpha resting", text_of(app.query_one("#agents")))
            await pilot.press("p")
            await pilot.pause()
            await pilot.click("#resume-btn")
            await pilot.pause()
            self.assertTrue(routing.is_up(self.conn, "alpha"))

    async def test_the_add_and_pause_forms_list_an_agent_name_with_brackets(self):
        # A str in a Select is read as markup: the list of agents would end the whole UI at x[/].
        for name in ("bot[dev]", "x[/]"):
            manage.add_agent(name, cmd="bot run")
        app = self.app()
        async with app.run_test(size=(120, 50)) as pilot:
            await pilot.pause()
            for key, field in (("a", "#to"), ("p", "#agent")):
                await pilot.press(key)
                await pilot.pause()
                agents = app.screen.query_one(field)
                agents.expanded = True  # the list of agents is drawn
                await pilot.pause()
                shown = [str(label) for label, _ in agents._options]
                self.assertTrue(any(label.startswith("bot[dev]") for label in shown), shown)
                agents.value = "x[/]"  # and the chosen one is drawn in the field
                await pilot.pause()
                self.assertEqual(agents.value, "x[/]")
                await pilot.press("escape", "escape")  # the list, then the form
                await until(pilot, lambda: len(app.screen_stack) == 1)
            self.assertEqual(len(app.screen_stack), 1)  # the UI is still up

    async def test_pause_refuses_a_bad_minutes_value_with_a_toast(self):
        app = self.app()
        toasts = []
        app.notify = lambda message, **kw: toasts.append(message)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            for bad in ("abc", "0", "-5", "nan", "inf", "1e308"):
                toasts.clear()
                await pilot.press("p")
                await pilot.pause()
                self.assertIsInstance(app.screen, tui.PauseScreen)
                app.screen.query_one("#minutes").value = bad
                await pilot.click("#pause-btn")
                await pilot.pause()
                self.assertIsInstance(app.screen, tui.PauseScreen)  # stays on the form to fix the value
                self.assertTrue(routing.is_up(self.conn, "alpha"))  # nothing was paused
                self.assertTrue(any("minutes" in m for m in toasts), bad)
                await pilot.press("escape")  # close the form so the next value gets a fresh button
                await pilot.pause()

    # ---- agents ----------------------------------------------------------

    def agents_file(self):
        return json.loads((Path(self.tmp.name) / "agents.json").read_text())

    async def open_agents(self, pilot, app):
        await pilot.pause()
        await pilot.press("A")
        await pilot.pause()
        self.assertIsInstance(app.screen, tui.AgentsScreen)
        return app.screen.query_one("#agent-list")

    async def test_shift_a_lists_the_agents_and_escape_goes_back(self):
        routing.set_down(self.conn, "beta", 60, "resting")
        app = self.app()
        async with app.run_test(size=(120, 40)) as pilot:
            listed = await self.open_agents(pilot, app)
            lines = [str(listed.get_option_at_index(i).prompt) for i in range(listed.option_count)]
            self.assertEqual(len(lines), 2)
            self.assertIn("alpha", lines[0])
            self.assertIn("2 at once", lines[0])
            self.assertIn("read only", lines[0])
            self.assertIn("resting", lines[1])
            await pilot.press("escape")
            await pilot.pause()
            self.assertNotIsInstance(app.screen, tui.AgentsScreen)
            self.assertEqual(app.query_one(DataTable).row_count, 2)  # the board's own table is untouched

    async def test_a_long_agents_file_path_wraps_instead_of_being_cut(self):
        long = Path(self.tmp.name) / ("a long folder name " * 4).strip() / "Application Support" / "agents.json"
        app = self.app()
        with mock.patch.object(tui.paths, "agents_file", return_value=long):
            async with app.run_test(size=(120, 40)) as pilot:
                await self.open_agents(pilot, app)
                shown = app.screen.query("#agents-box .hint").first()
                self.assertGreater(len(str(long)), shown.size.width)   # it cannot fit on one line
                self.assertGreaterEqual(shown.size.height, 2)           # so it takes a second one

    async def test_add_an_agent_with_a_command_and_a_folder_rule(self):
        app = self.app()
        async with app.run_test(size=(120, 50)) as pilot:
            listed = await self.open_agents(pilot, app)
            await pilot.press("a")
            await pilot.pause()
            self.assertIsInstance(app.screen, tui.AddAgentScreen)
            await pilot.press(*"gamma")
            app.screen.query_one("#command").value = "gamma run --read-only"
            app.screen.query_one("#command_edit").value = "gamma run --write"
            app.screen.query_one("#cwd").value = "~/notes"
            await pilot.press("ctrl+s")
            await until(pilot, lambda: "gamma" in self.agents_file())
            self.assertEqual(self.agents_file()["gamma"], {"cmd": ["gamma", "run", "--read-only", "{prompt}"],
                                                           "cmd_edit": ["gamma", "run", "--write", "{prompt}"],
                                                           "reply": "stdout", "cwd": "~/notes"})
            self.assertEqual(list(self.agents_file()), ["alpha", "beta", "gamma"])
            await until(pilot, lambda: listed.option_count == 3)
            self.assertEqual(app.screen.chosen(), "gamma")  # the new one is highlighted
            self.assertIn("starts in ~/notes", str(listed.get_option_at_index(2).prompt))

    async def test_add_an_agent_from_a_preset_that_needs_a_folder(self):
        app = self.app()
        async with app.run_test(size=(120, 50)) as pilot:
            await self.open_agents(pilot, app)
            await pilot.press("a")
            await pilot.pause()
            app.screen.query_one("#preset").value = "codex"
            app.screen.query_one("#command").value = "ignored with a preset"
            app.screen.query_one("#needs_cwd").value = True
            await pilot.press("ctrl+s")
            await until(pilot, lambda: "codex" in self.agents_file())
            added = self.agents_file()["codex"]
            self.assertEqual(added["cmd"], manage.presets()["codex"]["agent"]["cmd"])
            self.assertIs(added["needs_cwd"], True)

    async def test_a_bad_new_agent_is_refused_with_a_toast_and_the_file_stays(self):
        before = (Path(self.tmp.name) / "agents.json").read_text()
        app = self.app()
        async with app.run_test(size=(120, 50)) as pilot:
            await self.open_agents(pilot, app)
            with mock.patch.object(tui.AgentsScreen, "notify") as notify:
                for name, command in (("alpha", "x"), ("gamma", "")):  # a name that is taken; no command
                    await pilot.press("a")
                    await pilot.pause()
                    app.screen.query_one("#name").value = name
                    app.screen.query_one("#command").value = command
                    await pilot.press("ctrl+s")
                    await until(pilot, lambda: isinstance(app.screen, tui.AgentsScreen))
                self.assertEqual(notify.call_count, 2)
                self.assertTrue(all("not added" in call.args[0] for call in notify.call_args_list))
            self.assertEqual((Path(self.tmp.name) / "agents.json").read_text(), before)

    async def test_r_removes_the_highlighted_agent_only_after_yes(self):
        routing.set_down(self.conn, "alpha", 60, "resting")
        app = self.app()
        async with app.run_test(size=(120, 40)) as pilot:
            listed = await self.open_agents(pilot, app)
            self.assertEqual(app.screen.chosen(), "alpha")
            await pilot.press("r")
            await pilot.pause()
            self.assertIsInstance(app.screen, tui.AskScreen)
            self.assertIn("1 open task for it will wait", app.screen.question)  # self.first is for alpha
            await pilot.press(*"no", "enter")
            await pilot.pause()
            self.assertIn("alpha", self.agents_file())
            await pilot.press("r")
            await pilot.pause()
            await pilot.press(*"yes", "enter")
            await until(pilot, lambda: "alpha" not in self.agents_file())
            self.assertEqual(list(self.agents_file()), ["beta"])
            self.assertIsNone(routing.agent_row(self.conn, "alpha"))
            await until(pilot, lambda: listed.option_count == 1)
            await pilot.press("r")  # beta is the last agent: refused, and it stays
            await pilot.pause()
            await pilot.press(*"yes", "enter")
            await pilot.pause()
            self.assertEqual(list(self.agents_file()), ["beta"])

    async def test_e_hands_the_screen_to_the_editor_and_shows_what_doctor_said(self):
        app = self.app()
        async with app.run_test(size=(120, 40)) as pilot:
            await self.open_agents(pilot, app)
            with mock.patch.object(tui.AgentsScreen, "notify") as notify:
                await pilot.press("e")  # the test pilot has no terminal to hand over
                await pilot.pause()
                self.assertIn("minion-agents agent edit", notify.call_args.args[0])
                with mock.patch.object(tui.BoardApp, "suspend", return_value=contextlib.nullcontext()), \
                        mock.patch.object(tui.manage, "edit_agents",
                                          return_value=(["checking x", "error  a: needs a \"cmd\" list", "1 problem to fix"], 1)):
                    await pilot.press("e")
                    await pilot.pause()
                self.assertIn('1 problem to fix: a: needs a "cmd" list', notify.call_args.args[0])
                with mock.patch.object(tui.BoardApp, "suspend", return_value=contextlib.nullcontext()), \
                        mock.patch.object(tui.manage, "edit_agents", return_value=(["error: x is not valid JSON: y"], 1)):
                    await pilot.press("e")  # one line and no summary: said once, not twice
                    await pilot.pause()
                self.assertEqual(notify.call_args.args[0], "agents.json: x is not valid JSON: y")
                with mock.patch.object(tui.BoardApp, "suspend", return_value=contextlib.nullcontext()), \
                        mock.patch.object(tui.manage, "edit_agents", return_value=(["checking x", "all good"], 0)):
                    await pilot.press("e")
                    await pilot.pause()
                self.assertEqual(notify.call_args.args[0], "agents.json: all good")

    async def test_a_name_with_brackets_is_shown_as_typed_and_can_be_removed(self):
        # A str would be read as markup: [dev] vanishes from the line, and [/] ends the whole UI.
        for name in ("bot[dev]", "x[/]"):
            manage.add_agent(name, cmd="bot run")
        app = self.app()
        async with app.run_test(size=(120, 40)) as pilot:
            options = await self.open_agents(pilot, app)
            shown = [str(options.get_option_at_index(i).prompt).split()[0] for i in range(options.option_count)]
            self.assertEqual(shown[-2:], ["bot[dev]", "x[/]"])
            options.highlighted = options.option_count - 1
            await pilot.press("r")
            await until(pilot, lambda: isinstance(app.screen, tui.AskScreen))
            await pilot.press(*"yes", "enter")
            await until(pilot, lambda: isinstance(app.screen, tui.AgentsScreen))
            await pilot.pause()
        self.assertNotIn("x[/]", self.agents_file())
        self.assertIn("bot[dev]", self.agents_file())

    async def test_an_agent_with_an_empty_name_can_still_be_removed(self):
        path = Path(self.tmp.name) / "agents.json"
        path.write_text(json.dumps({"": {"cmd": ["x", "{prompt}"]}, **json.loads(path.read_text())}))
        app = self.app()
        async with app.run_test(size=(120, 40)) as pilot:
            await self.open_agents(pilot, app)
            await pilot.press("r")
            await until(pilot, lambda: isinstance(app.screen, tui.AskScreen))
            await pilot.press(*"yes", "enter")
            await until(pilot, lambda: isinstance(app.screen, tui.AgentsScreen))
            await pilot.pause()
        self.assertNotIn("", self.agents_file())

    async def test_a_bad_agents_file_opens_with_the_problem_and_nothing_to_remove(self):
        (Path(self.tmp.name) / "agents.json").write_text('{"alpha": {"cmd": ["x"], "parallel": "2"}}')
        app = self.app()
        async with app.run_test(size=(120, 40)) as pilot:
            options = await self.open_agents(pilot, app)
            self.assertEqual(options.option_count, 0)
            self.assertIn("parallel must be a whole number", text_of(app.screen.query_one("#agents-problem")))
            await pilot.press("r")
            await pilot.pause()
            self.assertIsInstance(app.screen, tui.AgentsScreen)

    async def test_e_without_an_editor_says_what_to_set(self):
        app = self.app()
        async with app.run_test(size=(120, 40)) as pilot:
            await self.open_agents(pilot, app)
            env = {k: v for k, v in os.environ.items() if k not in ("VISUAL", "EDITOR")}
            with mock.patch.object(tui.AgentsScreen, "notify") as notify, mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(tui.BoardApp, "suspend", return_value=contextlib.nullcontext()):
                await pilot.press("e")
                await pilot.pause()
            self.assertIn("$EDITOR", notify.call_args.args[0])

    async def test_after_a_remove_the_open_tasks_are_named_and_an_unreadable_board_is_a_warning(self):
        waiting = board.add(self.conn, "still for alpha", to="alpha")
        app = self.app()
        async with app.run_test(size=(120, 40)) as pilot:
            await self.open_agents(pilot, app)
            with mock.patch.object(tui.AgentsScreen, "notify") as notify:
                await pilot.press("r")
                await until(pilot, lambda: isinstance(app.screen, tui.AskScreen))
                await pilot.press(*"yes", "enter")
                await until(pilot, lambda: isinstance(app.screen, tui.AgentsScreen))
                await pilot.pause()
                self.assertIn("removed alpha", notify.call_args.args[0])
                self.assertIn(waiting, notify.call_args.args[0])
                with mock.patch.object(tui, "set_up", side_effect=sqlite3.OperationalError("database is locked")):
                    manage.add_agent("gamma", cmd="gamma run")
                    app.screen.refill(select="gamma")
                    await pilot.press("r")
                    await until(pilot, lambda: isinstance(app.screen, tui.AskScreen))
                    await pilot.press(*"yes", "enter")
                    await until(pilot, lambda: isinstance(app.screen, tui.AgentsScreen))
                    await pilot.pause()
                self.assertIn("could not check the board", notify.call_args.args[0])
        self.assertNotIn("gamma", self.agents_file())

    async def test_inside_a_dispatched_run_the_agents_cannot_be_changed(self):
        before = (Path(self.tmp.name) / "agents.json").read_text()
        app = self.app()
        async with app.run_test(size=(120, 40)) as pilot:
            await self.open_agents(pilot, app)
            with mock.patch.dict(os.environ, {"MINION_AGENTS_RUN": "t_1"}), \
                    mock.patch.object(tui.AgentsScreen, "notify") as notify:
                for key in ("a", "r", "e"):
                    await pilot.press(key)
                    await pilot.pause()
                    self.assertIsInstance(app.screen, tui.AgentsScreen, key)
                self.assertEqual(notify.call_count, 3)
        self.assertEqual((Path(self.tmp.name) / "agents.json").read_text(), before)

    async def test_no_agents_file_still_opens_and_can_add_the_first_agent(self):
        (Path(self.tmp.name) / "agents.json").unlink()
        app = self.app()
        async with app.run_test(size=(120, 50)) as pilot:
            listed = await self.open_agents(pilot, app)
            self.assertEqual(listed.option_count, 0)
            self.assertIn("press a to add one", text_of(app.screen.query_one("#agents-problem")))
            await pilot.press("r")  # nothing highlighted: nothing happens
            await pilot.pause()
            self.assertIsInstance(app.screen, tui.AgentsScreen)
            await pilot.press("a")
            await pilot.pause()
            await pilot.press(*"solo")
            app.screen.query_one("#command").value = "solo run"
            await pilot.press("ctrl+s")
            await until(pilot, lambda: (Path(self.tmp.name) / "agents.json").exists())
            self.assertEqual(list(self.agents_file()), ["solo"])

    async def test_dispatch_starts_a_separate_process(self):
        app = self.app()
        with mock.patch.object(tui.subprocess, "Popen") as popen:
            popen.return_value.poll.return_value = None
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                await pilot.press("d")
                await pilot.pause()
                await pilot.press("backspace", "2", "enter")
                await pilot.pause()
                self.assertEqual(popen.call_args.args[0][-3:], ["dispatch", "--jobs", "2"])
                self.assertIn("dispatching", text_of(app.query_one("#title")))
        self.assertTrue((Path(self.tmp.name) / "dispatch.log").exists())

    async def test_a_second_dispatch_is_refused_while_one_runs(self):
        app = self.app()
        with mock.patch.object(tui.subprocess, "Popen") as popen:
            popen.return_value.poll.return_value = None
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                await pilot.press("d", "enter")
                await pilot.pause()
                await pilot.press("d")
                await pilot.pause()
                self.assertNotIsInstance(app.screen, tui.AskScreen)
                self.assertEqual(popen.call_count, 1)


    async def test_a_result_is_shown_as_markdown(self):
        token = board.claim(self.conn, self.second, "alpha")
        board.done(self.conn, self.second, "alpha", "## Done\n\n| a | b |\n|---|---|\n| 1 | 2 |", token)
        app = self.app()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            await pilot.press("down")
            await pilot.pause()
            self.assertTrue(app.query_one("#d-body").source.startswith("## Done"))
            self.assertIn("Result", text_of(app.query_one("#d-label")))

    async def test_b_swaps_a_done_task_between_result_and_brief(self):
        token = board.claim(self.conn, self.second, "alpha")
        board.done(self.conn, self.second, "alpha", "## Done", token)
        self.conn.execute("UPDATE tasks SET body = 'second brief' WHERE id = ?", (self.second,))
        self.conn.commit()
        app = self.app()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            app.selected = self.second  # a finished task sorts last, so select it by hand
            app.refresh_board()
            await pilot.pause()
            side = app.query_one("#side")
            self.assertTrue(side.query_one("#d-body").source.startswith("## Done"))  # the result first
            self.assertEqual(text_of(side.query_one("#d-hint")), "b brief  ·  Enter full view")
            await pilot.press("b")
            await until(pilot, lambda: markdown_text(side.query_one("#d-body")) == "second brief")
            self.assertEqual(text_of(side.query_one("#d-label")), "Brief")
            self.assertEqual(text_of(side.query_one("#d-hint")), "b result  ·  Enter full view")
            await pilot.press("b")  # and back to the result
            await until(pilot, lambda: side.query_one("#d-body").source.startswith("## Done"))

    async def test_b_forgets_itself_when_another_task_is_selected(self):
        token = board.claim(self.conn, self.first, "alpha")
        board.done(self.conn, self.first, "alpha", "## Done one", token)
        token = board.claim(self.conn, self.second, "alpha")
        board.done(self.conn, self.second, "alpha", "## Done two", token)
        self.conn.execute("UPDATE tasks SET body = 'second brief' WHERE id = ?", (self.second,))
        self.conn.commit()
        app = self.app()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            app.selected = self.second
            app.refresh_board()
            await pilot.pause()
            await pilot.press("b")  # onto the brief
            await until(pilot, lambda: markdown_text(app.query_one("#d-body")) == "second brief")
            app.selected = self.first
            app.refresh_board()
            await pilot.pause()
            await until(pilot, lambda: markdown_text(app.query_one("#d-body")).startswith("## Done one"))
            self.assertEqual(text_of(app.query_one("#d-label")), "Result")  # the new task opens on its result

    async def test_markdown_waits_for_a_pane_with_width(self):
        # A pty that never reports a window size is 0x0, and Textual's Markdown loops forever at width 0
        # (the packaging smoke test covers the real thing). So nothing is rendered until the pane has
        # width, and the result still appears once it does.
        token = board.claim(self.conn, self.first, "alpha")
        board.done(self.conn, self.first, "alpha", "## Done\n\nsome **result** text", token)
        app = self.app()
        app.selected = self.first  # a finished task sorts last, so select it by hand

        async def run():
            async with app.run_test(size=(1, 1)) as pilot:
                await pilot.pause()
                before = app.query_one("#d-body").source
                await pilot.resize_terminal(120, 40)
                await pilot.pause(0.5)  # the pane looks again after 0.2 s
                return before, app.query_one("#d-body").source
        before, after = await asyncio.wait_for(run(), 30)
        self.assertEqual(before, "")
        self.assertTrue(after.startswith("## Done"))

    async def test_filter_narrows_the_list_and_escape_clears_it(self):
        app = self.app()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            await pilot.press("slash", *"alpha")
            await pilot.pause()
            table = app.query_one(DataTable)
            self.assertEqual(table.row_count, 1)  # only the task for alpha
            self.assertEqual(app.selected, self.first)
            self.assertIn("filter: alpha (1/2)", text_of(app.query_one("#title")))
            await pilot.press("enter")  # keeps the filter, returns to the list
            await pilot.pause()
            self.assertEqual(table.row_count, 1)
            self.assertIs(app.focused, table)
            await pilot.press("escape")
            await pilot.pause()
            self.assertEqual(table.row_count, 2)
            self.assertNotIn("filter", text_of(app.query_one("#title")))

    async def test_a_filter_with_no_match_says_so(self):
        app = self.app()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            await pilot.press("slash", *"zzz")
            await pilot.pause()
            self.assertEqual(app.query_one(DataTable).row_count, 0)
            self.assertIn("nothing matches", text_of(app.query_one("#d-head")))

    async def test_toasts_when_a_task_finishes_or_blocks_but_not_on_first_look(self):
        app = self.app()
        toasts = []
        app.notify = lambda message, **kw: toasts.append((kw.get("title"), message))
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            self.assertEqual(toasts, [])  # the first look at the board says nothing
            token = board.claim(self.conn, self.first, "alpha")
            board.done(self.conn, self.first, "alpha", "ok", token)
            self.conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = ?", (self.second,))
            app.refresh_board()
            await pilot.pause()
            self.assertEqual(sorted(title for title, _ in toasts), ["✓ done", "✗ blocked"])
            self.assertIn(self.first, dict((t, m) for t, m in toasts)["✓ done"])
            app.refresh_board()
            await pilot.pause()
            self.assertEqual(len(toasts), 2)  # no repeat

    async def test_a_toast_shows_brackets_as_written(self):
        # A toast reads a str as markup unless told not to: [odd] would vanish from it, and [/] would end the whole UI.
        odd = board.add(self.conn, "close the [/] tag [odd]")
        app = self.app()
        async with app.run_test(size=(120, 40), notifications=True) as pilot:
            await pilot.pause()
            token = board.claim(self.conn, odd, "alpha")
            board.done(self.conn, odd, "alpha", "ok", token)
            app.refresh_board()
            app.say("x[/] paused [dev]")
            await until(pilot, lambda: len(app.screen.query("Toast")) == 2)
            shown = "\n".join(str(toast.render()) for toast in app.screen.query("Toast"))
            self.assertIn("close the [/] tag [odd]", shown)
            self.assertIn("x[/] paused [dev]", shown)
            # The same for a task that blocks and for one whose agent has gone quiet.
            blocked, quiet = board.add(self.conn, "stuck [/] [here]"), board.add(self.conn, "left alone")
            board.claim(self.conn, quiet, "x[/]")
            app.refresh_board()
            self.conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = ?", (blocked,))
            self.conn.execute("UPDATE events SET at = at - 7200 WHERE task_id = ?", (quiet,))
            app.refresh_board()
            await until(pilot, lambda: len(app.screen.query("Toast")) == 4)
            shown = "\n".join(str(toast.render()) for toast in app.screen.query("Toast"))
            self.assertIn("stuck [/] [here]", shown)
            self.assertIn("(x[/]) has said nothing", shown)

    async def test_layout_follows_the_width(self):
        app = self.app()
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            self.assertFalse(app.query_one("#main").has_class("-narrow"))
            await pilot.resize_terminal(90, 40)
            await pilot.pause()
            self.assertTrue(app.query_one("#main").has_class("-narrow"))

    async def test_the_table_never_scrolls_sideways(self):
        board.add(self.conn, "a very long title " * 12, to="alpha")
        for width in (140, 90, 70):
            app = self.app()
            async with app.run_test(size=(width, 40)) as pilot:
                await pilot.pause()
                await pilot.pause()
                self.assertEqual(app.query_one(DataTable).max_scroll_x, 0, width)

    async def test_refresh_updates_rows_by_key_and_rebuilds_columns_only_on_resize(self):
        app = self.app()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            table = app.query_one(DataTable)
            keys = [row.key for row in table.ordered_rows]
            with mock.patch.object(app, "set_columns", wraps=app.set_columns) as columns:
                self.conn.execute("UPDATE tasks SET title = 'renamed' WHERE id = ?", (self.first,))
                self.conn.commit()
                app.refresh_board()
                await pilot.pause()
                columns.assert_not_called()  # a plain refresh leaves the columns alone
                self.assertEqual([row.key for row in table.ordered_rows], keys)  # same rows, updated in place
                self.assertIn("renamed", str(table.get_row(self.first)[-1]))
                await pilot.resize_terminal(90, 40)
                await until(pilot, lambda: table.size.width != app._columns_width)  # the layout settles at a new width
                app.refresh_board()
                await pilot.pause()
            self.assertGreaterEqual(columns.call_count, 1)  # a resize rebuilds the columns

    async def test_theme_and_view_are_remembered(self):
        app = self.app()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            app.theme = "nord"
            await pilot.press("t")
            await pilot.pause()
        saved = json.loads((Path(self.tmp.name) / "ui.json").read_text())
        self.assertEqual(saved, {"theme": "nord", "show_all": True})
        again = self.app()
        async with again.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            self.assertEqual((again.theme, again.show_all), ("nord", True))

    async def test_a_bad_saved_theme_falls_back(self):
        (Path(self.tmp.name) / "ui.json").write_text('{"theme": "no-such-theme"}')
        app = self.app()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            self.assertEqual(app.theme, tui.DEFAULT_THEME)

    async def test_no_agents_file_says_how_to_fix_it(self):
        (Path(self.tmp.name) / "agents.json").unlink()
        app = self.app()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            self.assertIn("minion-agents init", text_of(app.query_one("#agents")))

    async def test_a_bad_agents_file_shows_the_problem_not_missing(self):
        (Path(self.tmp.name) / "agents.json").write_text('{"alpha": {"cmd": ["x"], "parallel": "2"}}')
        app = self.app()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            line = text_of(app.query_one("#agents"))
            self.assertIn("parallel must be a whole number", line)
            self.assertNotIn("missing", line)

    async def test_agents_are_read_again_only_when_the_file_changes(self):
        app = self.app()
        with mock.patch.object(tui, "load_config", wraps=tui.load_config) as load:
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                app.refresh_board()
                app.refresh_board()
                await pilot.pause()
                self.assertEqual(load.call_count, 1)  # the refreshes reuse the file as it was
                (Path(self.tmp.name) / "agents.json").write_text(json.dumps({"gamma": {"cmd": ["z"]}}))
                app.refresh_board()
                await pilot.pause()
                self.assertEqual(load.call_count, 2)
                self.assertIn("gamma", text_of(app.query_one("#agents")))


if __name__ == "__main__":
    unittest.main()


class LineBreakTest(unittest.TestCase):
    def tokens(self, source):
        return [child.type for token in tui.keep_line_breaks().parse(source) for child in token.children or ()]

    def test_a_single_newline_becomes_a_hard_break(self):
        self.assertEqual(self.tokens("one\ntwo"), ["text", "hardbreak", "text"])
        self.assertNotIn("softbreak", self.tokens("one\ntwo\nthree"))

    def test_a_blank_line_still_starts_a_new_paragraph(self):
        kinds = [token.type for token in tui.keep_line_breaks().parse("one\n\ntwo")]
        self.assertEqual(kinds.count("paragraph_open"), 2)

    def test_code_blocks_are_left_alone(self):
        fence = [token for token in tui.keep_line_breaks().parse("```\na\nb\n```") if token.type == "fence"]
        self.assertEqual(fence[0].content, "a\nb\n")
