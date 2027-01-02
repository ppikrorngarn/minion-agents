"""`minion-agents ui`: the board full screen, with keys to act on it (Textual).

The dispatcher it starts is a separate process that keeps going if the UI is
closed; its output goes to the dispatch log (`minion-agents where` shows the path).
"""
import json
import math
import os
import sqlite3
import subprocess
import time
from collections import Counter

from markdown_it import MarkdownIt
from rich.table import Table
from rich.text import Text
from textual.app import App, ComposeResult, SuspendNotSupported
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, DataTable, Footer, Input, Label, Markdown, OptionList, Select, Static
from textual.widgets.option_list import Option

from . import manage, paths
from .board import approve, cancel, delete, plan_delete, reopen
from .config import ConfigError, load_config
from .db import APPROVED, BEAT, BLOCKED, CANCELLED, CLAIMED, COMMIT, CREATED, DONE, FAILED, FAN_OUT, HELD, HOOK, LIMITED, \
    NOTE, REOPENED, RELEASED, RUN, SESSION, get
from .dispatcher import RUN_VAR, self_command
from .forms import add_from_answers
from .routing import MAX_REST_MIN, is_up, set_down, set_up
from .view import CHIP_ORDER, agent_status, ago, board_view, event_text, holder_of, latest_events, level_of, not_reopened, row_cells, \
    approved_text, stamp, waiting_text

ICONS = {"running": "●", "STALE": "◐", "expired": "◌", "ready": "○", "waiting": "…", "held": "◇", "blocked": "✗", "done": "✓",
         "cancelled": "–"}
STATE_STYLE = {"running": "cyan", "blocked": "red", "expired": "yellow", "STALE": "bold yellow", "done": "green",
               "ready": "", "waiting": "dim", "held": "magenta", "cancelled": "dim"}
KIND_STYLE = {CREATED: "dim", CLAIMED: "cyan", NOTE: "yellow", DONE: "green", FAILED: "red",
              LIMITED: "yellow", BLOCKED: "red", COMMIT: "magenta", REOPENED: "cyan", RELEASED: "dim",
              BEAT: "dim", SESSION: "dim", APPROVED: "green", HELD: "magenta", FAN_OUT: "dim", CANCELLED: "dim", HOOK: "red",
              RUN: "dim"}
LEVELS = [("read only", "r"), ("edit files in the folder", "e"), ("edit, and the dispatcher commits", "c")]
DEFAULT_THEME = "tokyo-night"
NARROW = 110  # below this many columns the detail pane moves under the task list


class AddScreen(ModalScreen):
    """Form for a new task, or for a follow-up when `follows` is set. Dismisses with an answers dict, or None."""

    BINDINGS = [Binding("escape", "dismiss(None)", "Cancel"), Binding("ctrl+s", "submit", "Add")]
    DEFAULT_CSS = """
    AddScreen { align: center middle; background: $background 60%; }
    #form { width: 80; height: auto; max-height: 90%; border: round $accent; background: $surface; padding: 1 2; }
    #form .heading { text-style: bold; color: $accent; }
    #form Label { margin-top: 1; color: $text-muted; }
    #buttons { margin-top: 1; height: auto; }
    #buttons Button { margin-right: 2; }
    """

    def __init__(self, agents, follows=None):
        super().__init__()
        self.agents, self.follows = agents, follows

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="form"):
            yield Label(f"Follow-up to {self.follows}" if self.follows else "New task", classes="heading")
            yield Label("Title")
            yield Input(id="title", placeholder="what should the agent do?", compact=True)
            if not self.follows:
                yield Label("Agent")
                # Text, not str: a name is free text, and a str would be read as markup ([dev] hidden, [/] a crash).
                yield Select([("anyone", "")] + [(Text(name), name) for name in self.agents], value="", allow_blank=False,
                             compact=True, id="to")
            yield Checkbox("Only that agent (never reroute)" if not self.follows else "Only the same agent",
                           value=bool(self.follows), compact=True, id="strict")
            yield Label("May")
            yield Select(LEVELS, value="r", allow_blank=False, compact=True, id="level")
            if self.follows:
                yield Label("Folder (empty: the earlier task's)")
                yield Input(id="cwd", placeholder="needed to edit when the earlier task had none", compact=True)
            else:
                yield Label("Folder")
                yield Input(os.getcwd(), compact=True, id="cwd")
            yield Label("Brief")
            yield Input(id="body", placeholder="details, what done looks like", compact=True)
            yield Checkbox("Hold until approved (y on the board lets it run)", value=False, compact=True, id="hold")
            with Horizontal(id="buttons"):
                yield Button("Add (ctrl+s)", variant="primary", compact=True, id="add")
                yield Button("Cancel (esc)", compact=True, id="cancel")

    def on_mount(self):
        self.query_one("#title").focus()

    def action_submit(self):
        def value(name, default=""):
            found = self.query(f"#{name}")
            return found.first().value if found else default
        self.dismiss({"title": value("title"), "to": value("to") or "", "strict": bool(value("strict", False)),
                      "level": value("level", "r"), "cwd": value("cwd"), "body": value("body"),
                      "hold": bool(value("hold", False))})

    def on_button_pressed(self, event):
        self.dismiss(None) if event.button.id == "cancel" else self.action_submit()

    def on_input_submitted(self, event):
        if event.input.id == "title" and event.value.strip():
            self.action_submit()


class AskScreen(ModalScreen):
    """One question with one answer box. Dismisses with the text, or None."""

    BINDINGS = [Binding("escape", "dismiss(None)", "Cancel")]
    DEFAULT_CSS = """
    AskScreen { align: center middle; background: $background 60%; }
    #ask { width: 60; height: auto; border: round $accent; background: $surface; padding: 1 2; }
    """

    def __init__(self, question, default=""):
        super().__init__()
        self.question, self.default = question, default

    def compose(self) -> ComposeResult:
        with Vertical(id="ask"):
            yield Label(self.question, markup=False)  # the question may name an agent, and a name may hold [brackets]
            yield Input(self.default, id="answer")

    def on_mount(self):
        self.query_one("#answer").focus()

    def on_input_submitted(self, event):
        self.dismiss(event.value.strip())


class PauseScreen(ModalScreen):
    """Pause or resume one agent. Dismisses with (name, minutes or None to resume), or None."""

    BINDINGS = [Binding("escape", "dismiss(None)", "Cancel")]
    DEFAULT_CSS = """
    PauseScreen { align: center middle; background: $background 60%; }
    #pause { width: 60; height: auto; border: round $accent; background: $surface; padding: 1 2; }
    #pause Label { margin-top: 1; color: $text-muted; }
    #pause Horizontal { margin-top: 1; height: auto; }
    #pause Button { margin-right: 2; }
    """

    def __init__(self, conn, agents):
        super().__init__()
        self.conn, self.agents = conn, agents

    def compose(self) -> ComposeResult:
        options = [(Text(f"{name} ({'up' if is_up(self.conn, name) else 'resting'})"), name) for name in self.agents]
        with Vertical(id="pause"):
            yield Label("Agent")
            yield Select(options, allow_blank=False, id="agent")
            yield Label("Pause for how many minutes")
            yield Input("60", id="minutes")
            with Horizontal():
                yield Button("Pause", variant="warning", id="pause-btn")
                yield Button("Resume", variant="success", id="resume-btn")
                yield Button("Cancel", id="cancel")

    def on_button_pressed(self, event):
        name = self.query_one("#agent").value
        if event.button.id == "cancel":
            self.dismiss(None)
        elif event.button.id == "resume-btn":
            self.dismiss((name, None))
        else:
            raw = self.query_one("#minutes").value.strip()
            try:
                minutes = float(raw)
            except ValueError:
                minutes = 0.0
            if not math.isfinite(minutes) or not 0 < minutes <= MAX_REST_MIN:
                self.notify(f"minutes must be a number above 0, up to {MAX_REST_MIN}", severity="error")
                return  # stay on the form so the value can be fixed
            self.dismiss((name, minutes))


class AddAgentScreen(ModalScreen):
    """Form for one new agent: a preset, or a command of your own. Dismisses with add_agent's arguments, or None."""

    BINDINGS = [Binding("escape", "dismiss(None)", "Cancel"), Binding("ctrl+s", "submit", "Add")]
    DEFAULT_CSS = """
    AddAgentScreen { align: center middle; background: $background 60%; }
    #agent-form { width: 84; height: auto; max-height: 90%; border: round $accent; background: $surface; padding: 1 2; }
    #agent-form .heading { text-style: bold; color: $accent; }
    #agent-form Label { margin-top: 1; color: $text-muted; }
    #agent-buttons { margin-top: 1; height: auto; }
    #agent-buttons Button { margin-right: 2; }
    """

    def __init__(self, presets):
        super().__init__()
        self.presets = presets

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="agent-form"):
            yield Label("New agent", classes="heading")
            yield Label("Name (empty: the preset's name)")
            yield Input(id="name", placeholder="its name on the board", compact=True)
            yield Label("Start from")
            yield Select([("a command of my own", "")] + [(f"preset: {name}", name) for name in self.presets], value="",
                         allow_blank=False, compact=True, id="preset")
            yield Label("Command for read-only tasks (not with a preset)")
            yield Input(id="command", placeholder="program --its-read-only-flags", compact=True)
            yield Label("Command for edit tasks (empty: it never gets one)")
            yield Input(id="command_edit", placeholder="program --its-edit-flags", compact=True)
            yield Checkbox("The program reads the task from standard input", value=False, compact=True, id="stdin")
            yield Label("Folder it starts in when a read task names none (empty: the board's folder)")
            yield Input(id="cwd", placeholder="~/notes", compact=True)
            yield Checkbox("Only tasks that name a folder (never start without one)", value=False, compact=True,
                           id="needs_cwd")
            with Horizontal(id="agent-buttons"):
                yield Button("Add (ctrl+s)", variant="primary", compact=True, id="add")
                yield Button("Cancel (esc)", compact=True, id="cancel")

    def on_mount(self):
        self.query_one("#name").focus()

    def action_submit(self):
        def text(name):
            return self.query_one(f"#{name}").value.strip()
        preset = self.query_one("#preset").value or None
        self.dismiss({"name": text("name") or None, "preset": preset,
                      "cmd": None if preset else text("command") or None,
                      "cmd_edit": None if preset else text("command_edit") or None,
                      "stdin": bool(self.query_one("#stdin").value) and not preset,
                      "cwd": text("cwd") or None, "needs_cwd": bool(self.query_one("#needs_cwd").value)})

    def on_button_pressed(self, event):
        self.dismiss(None) if event.button.id == "cancel" else self.action_submit()


def agent_line(conn, name, spec):
    """One agent as a line of the agents list: what it may do, how many at once, its folder rule, and whether it rests."""
    folder = f"starts in {spec['cwd']}" if spec.get("cwd") else "needs a folder" if spec.get("needs_cwd") else ""
    return (f"{name:<20} {'read + edit' if spec.get('cmd_edit') else 'read only':<12} "
            f"{spec.get('parallel', 1)} at once   {'up' if is_up(conn, name) else 'resting':<8} {folder}").rstrip()


class AgentsScreen(ModalScreen):
    """The agents in agents.json, with keys to add one, remove one, or open the file in an editor."""

    BINDINGS = [Binding("escape,left", "dismiss(None)", "Back"), Binding("a", "add", "Add"),
                Binding("r", "remove", "Remove"), Binding("e", "edit", "Edit the file"), Binding("q", "app.quit", "Quit")]
    DEFAULT_CSS = """
    AgentsScreen { align: center middle; background: $background 60%; }
    #agents-box { width: 90; height: auto; max-height: 80%; border: round $accent; background: $surface; padding: 1 2; }
    #agents-box .heading { text-style: bold; color: $accent; }
    #agents-box .hint { margin-top: 1; color: $text-muted; width: 100%; }  /* full width, so a long path wraps */
    #agent-list { height: auto; max-height: 20; margin-top: 1; }
    """

    def __init__(self, conn):
        super().__init__()
        self.conn = conn

    def compose(self) -> ComposeResult:
        with Vertical(id="agents-box"):
            yield Label("Agents", classes="heading")
            yield Label(str(paths.agents_file()), classes="hint", markup=False)
            yield OptionList(id="agent-list")
            yield Label("", classes="hint", id="agents-problem", markup=False)
            yield Label("a add · r remove · e edit the file in your editor · esc back", classes="hint")

    def on_mount(self):
        self.refill()
        self.query_one("#agent-list").focus()

    def refill(self, select=None):
        """Read agents.json again and list its agents. A missing or bad file lists none and says why."""
        agents, lines, problem = {}, [], ""
        try:
            if paths.agents_file().exists():
                agents = load_config().agents
                # Text, not str: a name is free text, and a str would be read as markup ([dev] hidden, [/] a crash).
                lines = [Option(Text(agent_line(self.conn, name, spec)), id=name) for name, spec in agents.items()]
            else:
                problem = "no agents yet: press a to add one"
        except (ConfigError, OSError, sqlite3.Error) as err:
            agents, lines, problem = {}, [], str(err)
        options = self.query_one("#agent-list", OptionList)
        options.clear_options()
        options.add_options(lines)
        if agents:
            names = list(agents)
            options.highlighted = names.index(select) if select in names else 0
        self.query_one("#agents-problem").update(problem)

    def chosen(self):
        options = self.query_one("#agent-list", OptionList)
        return None if options.highlighted is None else options.get_option_at_index(options.highlighted).id

    def say(self, text, **how):
        """A toast with the text as it is: it may hold an agent's name or a path, which are not markup."""
        self.notify(text, markup=False, **how)

    def may_change(self):
        """Changing the agents is a person's call, as on the command line: not from inside a dispatched run."""
        run = os.environ.get(RUN_VAR)
        if run:
            self.say(f"refused: changing the agents is a person's call, and this runs inside task {run}", severity="error")
        return not run

    def action_add(self):
        if not self.may_change():
            return

        def finish(answers):
            if answers is None:
                return
            try:
                lines = manage.add_agent(**answers)
            except (ValueError, OSError) as err:
                self.say(f"not added: {err}", severity="error", timeout=10)
                return
            self.say(lines[0], timeout=6)
            self.refill(select=answers["name"] or answers["preset"])
        try:
            presets = manage.presets()
        except (ValueError, OSError) as err:
            self.say(f"could not read the presets: {err}", severity="error", timeout=10)
            return
        self.app.push_screen(AddAgentScreen(presets), finish)

    def action_remove(self):
        name = self.chosen()
        if name is None or not self.may_change():  # an empty name is still a name, if someone wrote one by hand
            return
        try:
            waiting = len(manage.open_tasks(self.conn, name))
        except sqlite3.Error:
            waiting = 0  # the question goes without the count; the answer after the remove says if the board is unreadable
        note = f" {waiting} open task{'s' * (waiting != 1)} for it will wait." if waiting else ""

        def finish(answer):
            if (answer or "").lower() != "yes":
                self.say(f"{name} not removed")
                return
            try:
                lines = manage.remove_agent(name)
            except (ValueError, OSError) as err:
                self.say(f"not removed: {err}", severity="error", timeout=10)
                return
            # agents.json is changed by now, so a board that cannot be read is a warning, as on the command line.
            try:
                set_up(self.conn, name)  # a rest row must not outlive its agent
                left = manage.open_tasks(self.conn, name)
            except sqlite3.Error as err:
                self.say(f"{lines[0]}; could not check the board for its open tasks: {err}", severity="warning", timeout=10)
            else:
                ids = ", ".join(row["id"] for row in left[:5]) + (f" and {len(left) - 5} more" if len(left) > 5 else "")
                self.say(lines[0] + (f"; {len(left)} open task{'s' * (len(left) != 1)} for it now wait{'s' * (len(left) == 1)}: {ids}"
                                     if left else ""), timeout=12 if left else 6)
            self.refill()
        self.app.push_screen(AskScreen(f"Remove {name} from agents.json?{note} Type yes"), finish)

    def action_edit(self):
        if not self.may_change():
            return
        try:
            with self.app.suspend():  # hand the terminal to the editor, then take it back
                lines, errors = manage.edit_agents()
        except SuspendNotSupported:
            self.say("this terminal cannot hand the screen to an editor; run: minion-agents agent edit",
                        severity="error", timeout=10)
            return
        except (ValueError, OSError) as err:
            self.say(str(err), severity="error", timeout=10)
            return
        if errors:
            found = "; ".join(line.split(None, 1)[1] for line in lines if line.lstrip().startswith("error"))
            # A file that is not JSON, or is gone, comes back as its one error line with no summary after it.
            self.say(f"{lines[-1]}: {found}" if len(lines) > 1 else f"agents.json: {found}", severity="error", timeout=15)
        else:
            self.say(f"agents.json: {lines[-1]}", timeout=6)
        self.refill(select=self.chosen())


def keep_line_breaks():
    """A Markdown parser that keeps a single newline as a line break: agents write briefs and results line by line,
    and plain Markdown would join those lines with a space."""
    def hard_breaks(state):
        for token in state.tokens:
            for child in token.children or ():
                if child.type == "softbreak":
                    child.type = "hardbreak"

    parser = MarkdownIt("gfm-like")
    parser.core.ruler.push("keep_line_breaks", hard_breaks)
    return parser


class TaskDetail(VerticalScroll):
    """One task in colour: title, who holds it, brief and result as Markdown, and its events.

    Used beside the list (the latest events) and full screen (everything).
    """

    DEFAULT_CSS = """
    TaskDetail #d-head { text-style: bold; height: auto; }
    TaskDetail #d-meta { height: auto; color: $text-muted; margin-bottom: 1; }
    TaskDetail #d-hint { height: auto; color: $text-muted; }
    TaskDetail .label { height: auto; text-style: bold; color: $accent; }
    TaskDetail Markdown { height: auto; margin: 0; padding: 0; background: transparent; }
    TaskDetail #d-events-label { margin-top: 1; }
    TaskDetail #d-events { height: auto; }
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._rendered = {}  # the Markdown text each section already shows, to skip a render that changes nothing
        self._pending = False  # a Markdown section is waiting for the pane to have a width
        self._wanted = None  # the last show() asked for, drawn again once the pane has a size
        self._brief = False  # beside the list: a task with both a brief and a result shows the result; b flips it

    def compose(self) -> ComposeResult:
        yield Static(id="d-head")
        yield Static(id="d-meta")
        yield Static(id="d-hint")
        yield Static(id="d-label", classes="label")
        yield Markdown(id="d-body", parser_factory=keep_line_breaks)
        yield Static(id="d-label2", classes="label")
        yield Markdown(id="d-body2", parser_factory=keep_line_breaks)
        yield Static(id="d-events-label", classes="label")
        yield Static(id="d-events")

    def set_markdown(self, name, text):
        """Show Markdown text, or hide the section when there is none. Skips a render that would change nothing,
        and never renders into a pane with no width: Textual's Markdown loops forever at width 0, which is what
        a terminal that reports no size gives."""
        widget = self.query_one(f"#{name}", Markdown)
        widget.display = bool(text)
        if self._rendered.get(name) == text:
            return True
        if text and self.size.width < 10:
            return False
        widget.update(text or "")
        self._rendered[name] = text
        return True

    def on_resize(self, event):
        """The pane has a size now: draw what was held back (what was last asked for, not an older task)."""
        if self._pending and self._wanted:
            self.show(*self._wanted)

    def show_message(self, head, body=""):
        """Nothing to show: a note in the title, and optionally some Markdown under it."""
        self._wanted, self._pending = None, False
        self.query_one("#d-head").update(Text(head, style="dim"))
        for name in ("d-meta", "d-hint", "d-label", "d-label2", "d-events-label", "d-events"):
            self.query_one(f"#{name}").update("")
        self.set_markdown("d-body", body)
        self.set_markdown("d-body2", "")

    def toggle_brief(self):
        """b beside the list: swap the brief and the result in a pane that has both."""
        if self._wanted:
            self._brief = not self._brief
            self.show(*self._wanted)

    def show(self, conn, task_id, full=False):
        """Fill the pane. full=True shows the brief and the result both, and every event."""
        if (self._wanted or (None, None))[1] != task_id:
            self._brief = False  # a new task starts on its result again
        self._wanted = (conn, task_id, full)
        task = get(conn, task_id)
        if task is None:  # deleted elsewhere while it was on screen
            self.show_message(f"{task_id} was deleted")
            return
        self.query_one("#d-head").update(Text(task["title"]))
        level = level_of(task)
        parts = [task["id"], f"for {task['assignee'] or 'anyone'}{' (strict)' if task['strict'] else ''}",
                 "read-only" if level == "read" else level]
        if task["status"] == "running":
            remaining = task["claim_expires"] - time.time()
            parts.append(f"held by {task['claimed_by']}, " + (f"{ago(remaining)} left" if remaining > 0 else "claim expired"))
        if task["attempts"]:
            parts.append(f"{task['attempts']} failed attempt{'s' * (task['attempts'] != 1)}")
        if task["follows"]:
            parts.append(f"follows {task['follows']}")
        if waiting_text(conn, task_id):
            parts.append(f"waiting {waiting_text(conn, task_id)}")
        if task["fanout"]:
            parts.append(f"fan-out {task['fanout']}")
        if task["status"] == "ready" and task["held"]:
            parts.append("held: y approves")
        lines = ["  ·  ".join(parts)]
        if task["cwd"]:
            lines.append(task["cwd"])
        if full:
            lines.append(f"created {stamp(task['created_at'])} by {task['created_by']}")
        self.query_one("#d-meta").update(Text("\n".join(lines)))
        if full:
            sections = [("Brief", task["body"])] if task["body"] else []
            sections += [("Result", task["result"])] if task["result"] is not None else []
        elif self._brief and task["body"]:
            sections = [("Brief", task["body"])]
        else:
            sections = [("Result", task["result"])] if task["result"] is not None else \
                [("Brief", task["body"])] if task["body"] else []
        sections += [("", "")] * (2 - len(sections))
        both = task["body"] and task["result"] is not None  # only then is there anything for b to swap
        parts = (["b " + ("result" if self._brief else "brief")] if both else []) + \
            ([] if full else ["Enter full view"])
        self.query_one("#d-hint").update(Text("  ·  ".join(parts), style="dim"))
        complete = True
        for (label, text), suffix in zip(sections, ("", "2"), strict=False):
            self.query_one(f"#d-label{suffix}").update(Text(label))
            complete &= self.set_markdown(f"d-body{suffix}", text)
        self.query_one("#d-events-label").update(Text("Events"))
        self.query_one("#d-events").update(events_table(conn, task["id"], None if full else 12, None if full else 300))
        self._pending = not complete  # a Markdown section is waiting for the pane to have a width


class TextScreen(ModalScreen):
    """One task full screen: the same colours as the pane beside the list, with the whole brief, result and history."""

    BINDINGS = [Binding("escape,left", "dismiss(None)", "Back"),
                Binding("q", "app.quit", "Quit")]  # a modal hides the app's own keys, so q is bound here too
    DEFAULT_CSS = """
    TextScreen { align: center middle; background: $background 60%; }
    #text { width: 90%; height: 90%; border: round $accent; background: $surface; padding: 1 2; }
    """

    def __init__(self, conn, task_id):
        super().__init__()
        self.conn, self.task_id = conn, task_id

    def compose(self) -> ComposeResult:
        yield TaskDetail(id="text")

    def on_mount(self):
        self.query_one("#text").border_title = f"{self.task_id}   esc back · q quit"
        self.refresh_task()
        self.set_interval(2, self.refresh_task)  # a running task keeps changing

    def refresh_task(self):
        self.query_one(TaskDetail).show(self.conn, self.task_id, full=True)


CHIP_STYLE = {"running": "black on cyan", "STALE": "black on yellow", "expired": "black on yellow",
              "ready": "black on white", "waiting": "white on blue", "held": "white on magenta", "blocked": "bold white on red", "done": "black on green",
              "cancelled": "dim",
              "sandbox": "bold black on yellow", "filter": "bold black on magenta"}


def chip(label, kind):
    """A coloured label, for the counts at the top."""
    return Text(f" {label} ", style=CHIP_STYLE.get(kind, "reverse"))


def counts_line(rows, show_all):
    """Chips for how many tasks are in each state."""
    counts = Counter(state for _, state, _ in rows)
    line = Text()
    for state in CHIP_ORDER:
        if counts[state]:
            recent = "" if show_all or state not in ("done", "cancelled") else " 1h"
            label = f"{ICONS[state]} {counts[state]} {state.lower()}{recent}"
            line.append_text(chip(label, state))
            line.append("  ")
    return line if line.plain else Text("board is empty", style="dim")


def agents_line(status, problem=""):
    """One chip per agent: up with its runs against its limit, or resting with the time left.

    With no agents, `problem` says why (a missing file, or what is wrong with it), not a guess.
    """
    line = Text("agents  ", style="dim")
    for a in status:
        if a["up"]:
            line.append(f"● {a['name']} ", style="green")
            line.append(f"{a['running']}/{a['parallel']}   ", style="dim")
        else:
            line.append(f"◌ {a['name']} resting {a['left']}   ", style="yellow")
    return line if status else Text(f"agents  {problem or 'none: agents.json is missing (run minion-agents init)'}", style="dim")


def events_table(conn, task_id, limit=12, cut=300):
    """The events of one task as a table, newest last. limit=None shows all of them, cut=None the whole text."""
    rows, total = latest_events(conn, task_id, limit)
    table = Table.grid(padding=(0, 2))
    table.add_column(style="dim", no_wrap=True)
    table.add_column(no_wrap=True)
    table.add_column(no_wrap=True)
    table.add_column(ratio=1, overflow="fold")
    if total > len(rows):
        table.add_row("", "", "", Text(f"… {total - len(rows)} earlier", style="dim"))
    for e in reversed(rows):
        body = " ".join(event_text(e).split())[:cut]
        # Text, not str: the name and the text come from the board, and a str would be read as markup.
        table.add_row(time.strftime("%H:%M:%S", time.localtime(e["at"])),
                      Text(e["agent"]), Text(e["kind"], style=KIND_STYLE.get(e["kind"], "")), Text(body))
    return table


class BoardApp(App):
    TITLE = "minion-agents"
    BINDINGS = [
        Binding("a", "add", "Add"),
        Binding("f", "follow_up", "Follow-up"),
        Binding("y", "approve", "Approve"),
        Binding("x", "cancel", "Cancel"),
        Binding("o", "reopen", "Reopen"),
        Binding("D", "delete", "Delete"),
        Binding("d", "dispatch", "Dispatch"),
        Binding("p", "pause", "Pause/resume"),
        Binding("A", "agents", "Agents"),
        Binding("t", "toggle_all", "All/recent"),
        Binding("slash", "filter", "Filter"),
        Binding("b", "brief", "Brief/result", show=False),  # the pane hint advertises it; the footer must keep q Quit down to ~145 cols
        Binding("enter", "open", "Open full view"),
        Binding("escape", "clear_filter", show=False),
        Binding("q", "quit", "Quit"),
        Binding("j", "move(1)", show=False),
        Binding("k", "move(-1)", show=False),
    ]
    CSS = """
    #top { height: auto; padding: 0 1; background: $panel; }
    #title { height: 1; text-style: bold; }
    #chips { height: 1; }
    #agents { height: 1; }
    #main { height: 1fr; }
    #tasks { width: 3fr; height: 1fr; }
    #side { width: 2fr; height: 1fr; border-left: solid $primary 50%; padding: 0 2; }
    #main.-narrow { layout: vertical; }
    #main.-narrow #tasks { width: 100%; height: 1fr; }
    #main.-narrow #side { width: 100%; height: 1fr; border-left: none; border-top: solid $primary 50%; }
    #search { dock: bottom; display: none; margin-bottom: 1; height: 1; }
    #search.-shown { display: block; }
    DataTable { background: transparent; }
    """

    def __init__(self, conn, stale_min=15, every=2):
        super().__init__()
        self.conn, self.stale_min, self.every = conn, stale_min, every
        self.selected, self.show_all, self.proc = None, False, None
        self.filter, self.states = "", None
        self._agents, self._agents_key, self.agents_problem = {}, None, ""
        self._columns_width = None  # the table width the columns were last built for

    # ---- layout ----------------------------------------------------------

    def compose(self) -> ComposeResult:
        with Vertical(id="top"):
            yield Static(id="title")
            yield Static(id="chips")
            yield Static(id="agents")
        with Horizontal(id="main"):
            yield DataTable(id="tasks", cursor_type="row", zebra_stripes=False)
            yield TaskDetail(id="side")
        yield Input(id="search", placeholder="filter by title, agent, id or state; esc clears", compact=True)
        yield Footer()

    def on_mount(self):
        self.load_settings()
        table = self.query_one(DataTable)
        self.refresh_board()
        self.set_interval(self.every, self.refresh_board)
        self.theme_changed_signal.subscribe(self, lambda theme: self.save_settings())
        table.focus()

    def on_resize(self, event):
        self.query_one("#main").set_class(event.size.width < NARROW, "-narrow")
        self.call_after_refresh(self.refresh_board)

    def set_columns(self, table):
        """The title gets whatever width the other columns leave, so the table never scrolls sideways."""
        fixed = (("", "icon", 2), ("id", "id", 12), ("agent", "agent", 10), ("last", "last", 9))
        room = table.size.width - sum(w for _, _, w in fixed) - 2 * (len(fixed) + 1) - 2  # cell padding, scrollbar
        table.clear(columns=True)
        for label, key, width in fixed:
            table.add_column(label, key=key, width=width)
        table.add_column("title", key="title", width=max(15, room))

    # ---- remembered choices ----------------------------------------------

    @property
    def settings_file(self):
        return paths.agents_file().parent / "ui.json"

    def load_settings(self):
        theme = DEFAULT_THEME
        try:
            saved = json.loads(self.settings_file.read_text())
            theme, self.show_all = saved.get("theme", theme), bool(saved.get("show_all", False))
        except (OSError, ValueError):
            pass
        try:
            self.theme = theme
        except Exception:  # a theme name from a newer or older Textual
            self.theme = DEFAULT_THEME

    def save_settings(self):
        try:
            self.settings_file.parent.mkdir(parents=True, exist_ok=True)
            self.settings_file.write_text(json.dumps({"theme": self.theme, "show_all": self.show_all}))
        except OSError:
            pass  # remembering the theme is a convenience, not a requirement

    # ---- the board -------------------------------------------------------

    def agents(self):
        """The agents from agents.json, read again only when the file changes (its mtime), not on every refresh.

        A missing or bad file gives no agents; agents_problem holds the message for the top line.
        """
        path = paths.agents_file()
        try:
            key = (str(path), path.stat().st_mtime)
        except OSError:
            key = (str(path), None)
        if key != self._agents_key:
            self._agents_key = key
            try:
                self._agents, self.agents_problem = load_config().agents, ""
            except ConfigError as err:
                self._agents, self.agents_problem = {}, str(err)
        return self._agents

    @property
    def dispatching(self):
        return self.proc is not None and self.proc.poll() is None

    def matches(self, task, state):
        needle = self.filter.lower()
        if not needle:
            return True
        haystack = " ".join(str(x or "") for x in (task["id"], task["title"], task["claimed_by"], task["assignee"], state))
        return needle in haystack.lower()

    def update_rows(self, table, rows, t):
        """Update the rows by task id. The rows are cleared and re-added only when their order or membership
        changes (a filter, or a task moving to the finished end); otherwise each cell is updated in place."""
        cells = {}
        for task, state, _ in rows:
            who, level, last, left = row_cells(task, state, t)
            cells[task["id"]] = (Text(ICONS[state], style=STATE_STYLE.get(state, "")), Text(task["id"], style="dim"),
                                 Text(who, overflow="ellipsis", no_wrap=True), Text(last, style="dim"),
                                 Text(task["title"], style="dim" if state in ("done", "cancelled") else "",
                                      overflow="ellipsis", no_wrap=True))
        if list(cells) != [row.key.value for row in table.ordered_rows]:
            table.clear()  # rows only; the columns stay
            for task_id, row in cells.items():
                table.add_row(*row, key=task_id)
        else:
            for task_id, row in cells.items():
                for key, value in zip(("icon", "id", "agent", "last", "title"), row, strict=True):
                    table.update_cell(task_id, key, value)

    def refresh_board(self):
        t, all_rows, summary = board_view(self.conn, self.stale_min, self.show_all)
        rows = [row for row in all_rows if self.matches(row[0], row[1])]
        self.announce_changes(all_rows)
        table = self.query_one(DataTable)
        if table.size.width != self._columns_width:
            self.set_columns(table)
            self._columns_width = table.size.width
        self.update_rows(table, rows, t)
        ids = [task["id"] for task, _, _ in rows]
        if self.selected not in ids:
            self.selected = ids[0] if ids else None
        if self.selected:
            table.move_cursor(row=ids.index(self.selected), animate=False)
        title = Text(f"minion-agents  {time.strftime('%H:%M:%S', time.localtime(t))}", style="bold")
        if paths.is_sandboxed():
            title.append("  ")
            title.append_text(chip("sandbox", "sandbox"))
        if self.dispatching:
            title.append("   dispatching…", style="cyan")
        if self.filter:
            title.append("  ")
            title.append_text(chip(f"filter: {self.filter} ({len(rows)}/{len(all_rows)})", "filter"))
        self.query_one("#title").update(title)
        self.query_one("#chips").update(counts_line(all_rows, self.show_all))
        self.query_one("#agents").update(agents_line(agent_status(self.conn, self.agents(), all_rows), self.agents_problem))
        self.show_detail()

    def announce_changes(self, rows):
        """A toast when a task finishes, blocks or goes stale. The first look at the board says nothing."""
        now = {task["id"]: (state, task) for task, state, _ in rows}
        if self.states is not None:
            for task_id, (state, task) in now.items():
                before = self.states.get(task_id)
                if before is None or before == state:
                    continue
                who = holder_of(task)
                if state == "done":
                    self.notify(f"{task_id} done by {who}\n{task['title']}", title="✓ done", timeout=8, markup=False)
                elif state == "blocked":
                    self.notify(f"{task_id}\n{task['title']}", title="✗ blocked", severity="error", timeout=10, markup=False)
                elif state == "STALE":
                    self.notify(f"{task_id} ({who}) has said nothing for {self.stale_min} min", title="◐ stale",
                                severity="warning", timeout=10, markup=False)
        self.states = {task_id: state for task_id, (state, _) in now.items()}

    def show_detail(self):
        try:
            side = self.query_one("#side", TaskDetail)
        except NoMatches:
            return  # a row event that arrives while the app starts or closes, with no pane to show it in
        if not self.selected:
            side.show_message("nothing matches the filter" if self.filter else "no tasks",
                              "" if self.filter else "Press **a** to add a task.")
        else:
            side.show(self.conn, self.selected)

    def on_data_table_row_highlighted(self, event):
        if event.row_key is not None and event.row_key.value is not None:
            self.selected = event.row_key.value
            self.show_detail()

    def on_data_table_row_selected(self, event):
        self.action_open()

    def say(self, message):
        """A toast with the text as it is: it may hold a title, a name, a path or an error, which are not markup."""
        self.notify(message, timeout=6, markup=False)

    # ---- actions ---------------------------------------------------------

    def action_move(self, step: int):
        table = self.query_one(DataTable)
        table.action_cursor_down() if step > 0 else table.action_cursor_up()

    def action_open(self):
        if self.selected:
            self.push_screen(TextScreen(self.conn, self.selected))

    def action_brief(self):
        self.query_one("#side", TaskDetail).toggle_brief()

    def action_filter(self):
        box = self.query_one("#search")
        box.add_class("-shown")
        box.focus()

    def on_input_changed(self, event):
        if event.input.id == "search":
            self.filter = event.value.strip()
            self.refresh_board()

    def on_input_submitted(self, event):
        if event.input.id == "search":
            self.query_one(DataTable).focus()  # keep the filter, go back to the list

    def action_clear_filter(self):
        box = self.query_one("#search")
        if box.has_class("-shown") or self.filter:
            box.value = ""
            box.remove_class("-shown")
            self.filter = ""
            self.query_one(DataTable).focus()
            self.refresh_board()

    def action_toggle_all(self):
        self.show_all = not self.show_all
        self.say("showing every task" if self.show_all else "showing open tasks and the last hour")
        self.save_settings()
        self.refresh_board()

    def action_add(self):
        def finish(answers):
            if answers is not None:
                task_id, message = add_from_answers(self.conn, answers)
                self.selected = task_id or self.selected
                self.say(message)
                self.refresh_board()
        self.push_screen(AddScreen(self.agents()), finish)

    def action_follow_up(self):
        if not self.selected:
            return
        earlier = self.selected

        def finish(answers):
            if answers is not None:
                task_id, message = add_from_answers(self.conn, answers, follows=earlier)
                self.selected = task_id or self.selected
                self.say(message)
                self.refresh_board()
        self.push_screen(AddScreen(self.agents(), follows=earlier), finish)

    def action_approve(self):
        if self.selected:
            try:
                self.say(approved_text(self.conn, self.selected, approve(self.conn, self.selected)))
            except (ValueError, OSError) as err:
                self.say(f"not approved: {err}")
            self.refresh_board()

    def action_cancel(self):
        if self.selected:
            ok = cancel(self.conn, self.selected, reason="from the board")
            self.say(f"cancelled {self.selected} (o reopens it)" if ok
                     else f"{self.selected} is running, done or already cancelled")
            self.refresh_board()

    def action_reopen(self):
        if self.selected:
            ok = reopen(self.conn, self.selected)
            self.say(f"reopened {self.selected}" if ok else not_reopened(self.conn, self.selected))
            self.refresh_board()

    def action_delete(self):
        if not self.selected:
            return
        task_id = self.selected
        gone, keep = plan_delete(self.conn, [task_id])
        if not gone:
            self.say(f"{task_id} stays: {keep[task_id]}")
            return

        def finish(answer):
            if (answer or "").lower() != "yes":
                self.say(f"{task_id} not deleted")
                return
            problems = []
            gone, keep = delete(self.conn, [task_id], warn=problems.append)
            self.say((f"deleted {task_id}" + "".join(f"; {p}" for p in problems)) if gone
                     else f"{task_id} stays: {keep[task_id]}")
            self.selected = None
            self.refresh_board()
        self.push_screen(AskScreen(f"Delete {task_id} for good, with its events and run logs? Type yes"), finish)

    def action_dispatch(self):
        if self.dispatching:
            self.say("a dispatcher started from here is still running")
            return

        def finish(jobs):
            if jobs is None:
                return
            if not jobs.isdigit() or int(jobs) < 1:
                self.say("cancelled: jobs must be a number of 1 or more")
                return
            log_path = paths.log_file()
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(log_path, "a") as log_file:
                self.proc = subprocess.Popen([*self_command(), "dispatch", "--jobs", jobs], stdout=log_file,
                                             stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)
            self.say(f"dispatching with --jobs {jobs}; output in {log_path}")
            self.refresh_board()
        self.push_screen(AskScreen("Run how many tasks at once?", "3"), finish)

    def action_pause(self):
        agents = self.agents()
        if not agents:
            self.say(self.agents_problem or "no agents: agents.json is missing")
            return

        def finish(answer):
            if answer is None:
                return
            name, minutes = answer
            if minutes is None:
                set_up(self.conn, name)
                self.say(f"{name} resumed")
            else:
                set_down(self.conn, name, minutes, "paused by hand")
                self.say(f"{name} paused for {minutes:g} min")
            self.refresh_board()
        self.push_screen(PauseScreen(self.conn, agents), finish)


    def action_agents(self):
        self.push_screen(AgentsScreen(self.conn), lambda _: self.refresh_board())


def run_ui(conn, stale_min=15, every=2):
    BoardApp(conn, stale_min, every).run()
