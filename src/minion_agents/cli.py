"""The minion-agents command line."""
import argparse
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import sys
import time
import sqlite3
from pathlib import Path

from . import __version__
from .board import ME, add, approve, beat, cancel, check_new_task, checks_of, claim, claim_next, delete, done, fan_out, note, \
    pick_for_delete, plan_delete, release, reopen, siblings
from .config import ConfigError, load_config
from .db import connect, get
from .dispatcher import CHECK_EVERY, RUN_VAR, dispatch
from .limits import COOLDOWN_MIN, MAX_RUN_SECONDS, MAX_SECONDS
from .loops import Loop
from .manage import add_agent, edit_agents, open_tasks, presets, remove_agent
from .routing import MAX_REST_MIN, agent_row, command_for, is_up, set_down, set_up
from .setup import doctor, init
from . import paths
from .view import for_whom, level_of, list_tasks, not_reopened, parse_when, render_compare, render_status, render_task, shown_status, \
    waiting_text, approved_text, stamp, task_events

PLACEHOLDER = re.compile(r"\{([A-Z][A-Z0-9_]*)\}")  # {LIKE_THIS} in a brief file, filled with --fill
PERSONS_CALL = ("ok", "reopen", "cancel", "delete", "down", "up", "init", "agent")  # refused inside a dispatched run
PRE_BOARD = ("where", "init", "doctor", "agent")  # commands that work without opening the board first

DOC = """\
minion-agents: a shared task board for a team of AI agents.

State lives in one SQLite file, so no agent owns it and any agent can pick up
where another stopped. `minion-agents dispatch` is the only orchestrator and it is
plain code: it starts an agent for each ready task, records the reply word for
word, and reroutes when an agent fails or runs out of tokens.

Agents with a shell can also work the board themselves:
    minion-agents next --as NAME         take the next task
    minion-agents note <id> --as NAME    leave a checkpoint
    minion-agents done <id> --as NAME --result "..."

The dispatcher learns how to start each agent from agents.json (`minion-agents init`
writes a template; `minion-agents agent add --preset NAME` adds a ready-made one).
Agent names are free text; the board does not care.

A task is read-only unless it was added with --edit. Each agent has one
command for read tasks and, if you trust it with changes, a second one for
edit tasks.
"""


def build_parser():
    """Every command, its flags, and the function that runs it (set_defaults(func=...))."""
    p = argparse.ArgumentParser(prog="minion-agents", description=DOC, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version=f"minion-agents {__version__}")
    p.add_argument("--home", metavar="DIR", help="keep the board, agents.json and log in DIR (same as $MINION_AGENTS_HOME)")
    sub = p.add_subparsers(dest="cmd", required=True)

    def cmd(name, help, func, task=False, who=False):
        sp = sub.add_parser(name, help=help)
        sp.set_defaults(func=func)
        if task:
            sp.add_argument("id")
        if who:
            sp.add_argument("--as", dest="agent", default=ME, help=f"agent name (default: $MINION_AGENTS_AGENT or {ME})")
        return sp

    sp = cmd("add", "create a task", cmd_add)
    sp.add_argument("title")
    body = sp.add_mutually_exclusive_group()
    body.add_argument("--body", default="", help="the brief: goal, folder, what is known, what done looks like")
    body.add_argument("--body-file", metavar="PATH", help="read the brief from a file, or from stdin with -")
    sp.add_argument("--fill", action="append", default=[], metavar="KEY=VALUE",
                    help="replace {KEY} in the brief with VALUE, or with a file's text when VALUE is @PATH; repeatable. "
                         "A {KEY} left unfilled is refused")
    sp.add_argument("--to", action="append", metavar="AGENT",
                    help="agent this task is for; others take it only if that agent fails. "
                         "Given twice or more: one strict task per agent with the same brief (see compare)")
    sp.add_argument("--strict", action="store_true", help="with --to: never reroute, wait for that agent")
    sp.add_argument("--model", help="with --to: the model that agent runs, filled into {model} in its commands; "
                         "the task never moves to another agent. A --follow task for the same agent keeps the earlier one's model")
    sp.add_argument("--cwd", help="folder the agent starts in")
    sp.add_argument("--edit", action="store_true", help="let the agent change files in that folder (default: read-only)")
    sp.add_argument("--commit", action="store_true",
                    help="implies --edit: when the agent finishes, the dispatcher commits the files it changed (never pushes)")
    sp.add_argument("--follow", metavar="ID",
                    help="continue task ID's conversation: same agent and folder, resuming its session if it has one")
    sp.add_argument("--after", action="append", default=[], metavar="ID",
                    help="wait for task ID: nobody may take this task until ID is done; repeatable. Refused for a "
                         "cancelled task, which never will be. For waiting on something outside the board use --until "
                         "(a merge) or --hold and `minion-agents ok` (a review)")
    sp.add_argument("--until", action="append", default=[], metavar="COMMAND",
                    help="wait until this shell command exits 0; repeatable, all must pass. The dispatcher runs it as you, "
                         "once per pass (60 s limit), for a task that is otherwise free, and a pass keeps it for good. "
                         "`minion-agents ok <id>` passes it by hand (on a held task, the first `ok` only lifts the hold). Refused inside a run: it is a person's call")
    sp.add_argument("--hold", action="store_true",
                    help="nobody may take the task until a person runs `minion-agents ok <id>`; for work that acts outside the machine")
    sp.add_argument("--by", default=ME)
    sp = cmd("list", "list tasks", cmd_list)
    sp.add_argument("--all", action="store_true", help="include done and cancelled tasks")
    sp.add_argument("--since", metavar="DATE", help="only tasks last changed on or after DATE (local; implies --all)")
    sp.add_argument("--until", metavar="DATE", help="only tasks last changed on or before DATE (a bare date means its whole day)")
    sp.add_argument("--json", action="store_true")
    sp = cmd("show", "show one task with its events", cmd_show, task=True)
    sp.add_argument("--json", action="store_true")
    sp = cmd("compare", "show every answer of a fan-out group (a task added with --to twice or more), one under another",
             cmd_compare, task=True)
    sp.add_argument("--json", action="store_true")
    sp = cmd("claim", "take a task", cmd_claim, task=True, who=True)
    ttl_help = f"seconds before the claim expires: above 0, up to {MAX_SECONDS} (default 900)"
    sp.add_argument("--ttl", type=float, default=900, help=ttl_help)
    sp.add_argument("--steal", action="store_true", help="take it even if it is for another agent")
    sp = cmd("next", "take the oldest free task for you", cmd_next, who=True)
    sp.add_argument("--ttl", type=float, default=900, help=ttl_help)
    sp = cmd("note", "leave a checkpoint or comment", cmd_note, task=True, who=True)
    sp.add_argument("text")
    token_help = "the token from claim or next: act only if that claim still holds"
    sp = cmd("beat", "extend your claim", cmd_beat, task=True, who=True)
    sp.add_argument("--ttl", type=float, default=900, help=ttl_help)
    sp.add_argument("--token", help=token_help)
    sp = cmd("done", "finish a task you hold", cmd_done, task=True, who=True)
    sp.add_argument("--result", required=True)
    sp.add_argument("--token", help=token_help)
    sp = cmd("release", "hand back a task you hold", cmd_release, task=True, who=True)
    sp.add_argument("--reason", default="")
    sp.add_argument("--token", help=token_help)
    cmd("reopen", "put a blocked, done or cancelled task back to ready", cmd_reopen, task=True)
    sp = cmd("cancel", "take a task off the board: one that is ready, held, blocked, or whose run died", cmd_cancel, task=True)
    sp.add_argument("--stop", action="store_true",
                    help="also when an agent is running it: the dispatcher that started it stops it within seconds "
                         "and does not try again. Files it changed so far stay changed")
    sp.add_argument("--reason", default="")
    sp.add_argument("--by", default=ME)
    sp = cmd("delete", "remove tasks for good, with their events and run logs (no undo); a running task is kept",
             cmd_delete)
    sp.add_argument("ids", nargs="*", metavar="ID", help="the tasks to delete")
    which = sp.add_mutually_exclusive_group()
    which.add_argument("--finished", action="store_true", help="every done and cancelled task")
    which.add_argument("--all", action="store_true", help="every task that is not running")
    sp.add_argument("--before", metavar="DATE",
                    help="with --finished or --all: only tasks last changed before DATE (local; a bare date means its start)")
    sp.add_argument("--dry-run", action="store_true", help="print what would be deleted and stop")
    sp.add_argument("--yes", action="store_true", help="do not ask; needed when there is no terminal to ask in")
    sp = cmd("ok", "approve a task added with --hold, or pass its --until checks by hand, so an agent may take it", cmd_ok, task=True)
    sp.add_argument("--by", default=ME)
    sp = cmd("agents", "show which agents the dispatcher can start", cmd_agents)
    sp.add_argument("--expanded", action="store_true", help="also print every command, with $lists filled in")
    sp = cmd("agent", "add, remove or edit one agent in agents.json (see: minion-agents agent presets)", cmd_agent)
    act = sp.add_subparsers(dest="action", required=True)
    ap = act.add_parser("add", help="add one agent after the ones already there, from a preset or your own command")
    ap.add_argument("name", nargs="?", help="the agent's name on the board (default: the preset's name)")
    ap.add_argument("--preset", metavar="NAME", help="a ready-made entry for a real agent program; `agent presets` lists them")
    ap.add_argument("--cmd", dest="command", metavar="'COMMAND'", help="the command for read-only tasks; give it the most restrictive flags the program has")
    ap.add_argument("--cmd-edit", dest="command_edit", metavar="'COMMAND'", help="with --cmd: the command for --edit tasks; leave it out and the agent never gets one")
    ap.add_argument("--stdin", action="store_true",
                    help="with --cmd: the program reads the task from standard input, so no {prompt} word is added")
    ap.add_argument("--cwd", metavar="DIR", help="the folder the agent starts in for a read task that names none "
                                                 "(default: the board's folder)")
    ap.add_argument("--needs-cwd", action="store_true",
                    help="the agent only takes a task that has a folder of its own; not with --cwd")
    ap.add_argument("--force", action="store_true", help="replace an agent of the same name")
    ap = act.add_parser("remove", help="take one agent out of agents.json; its open tasks are listed")
    ap.add_argument("name")
    act.add_parser("edit", help="open agents.json in $VISUAL or $EDITOR, then run doctor on it")
    act.add_parser("presets", help="list the ready-made agents `agent add --preset` knows")
    sp = cmd("down", "mark an agent unavailable", cmd_down)
    sp.add_argument("name")
    sp.add_argument("--minutes", type=float, default=COOLDOWN_MIN,
                    help=f"how long: above 0, up to {MAX_REST_MIN}, about 69 days (default {COOLDOWN_MIN})")
    sp.add_argument("--reason", default="")
    sp = cmd("up", "mark an agent available again", cmd_up)
    sp.add_argument("name")
    sp = cmd("dispatch", "start agents for free tasks", cmd_dispatch)
    sp.add_argument("--loop", type=float, metavar="SECONDS", help="keep running, one pass every SECONDS")
    sp.add_argument("--timeout", type=int, default=600,
                    help="seconds one agent run may take unless the agent sets its own \"timeout\" "
                         f"(default 600, up to {MAX_RUN_SECONDS})")
    sp.add_argument("--jobs", type=int, default=1, metavar="N",
                    help="run up to N tasks at once; one agent runs one at a time unless it sets \"parallel\" (default 1)")
    sp.add_argument("--dry-run", action="store_true")
    sp = cmd("status", "print the board as text: open tasks, resting agents, latest events (for agents and scripts)", cmd_status)
    sp.add_argument("--stale", type=float, default=15, metavar="MINUTES",
                    help="flag a running task with no event for this long (default 15)")
    sp = cmd("init", "write a starter agents.json (a template, or your own agents with --agent)", cmd_init)
    sp.add_argument("--agent", action="append", default=[], metavar="NAME='COMMAND'",
                    help="describe one agent that answers on stdout, for example --agent mybot='mybot run'; repeatable")
    sp.add_argument("--force", action="store_true", help="replace an existing agents.json")
    cmd("doctor", "check agents.json: programs exist, placeholders and reply modes are valid", cmd_doctor)
    cmd("where", "show which files minion-agents is using, and why", cmd_where)
    sp = cmd("ui", "full-screen board you can act on: add, follow up, approve, cancel, reopen, delete, dispatch, pause, agents", cmd_ui)
    sp.add_argument("--stale", type=float, default=15, metavar="MINUTES")
    return p


def check_args(a, p):
    """Per-command argument checks, before anything touches the board."""
    if a.cmd == "down" and not 0 < a.minutes <= MAX_REST_MIN:
        p.error(f"--minutes must be a number above 0, up to {MAX_REST_MIN}")  # as in the UI; `up` ends a rest early
    if a.cmd == "dispatch" and a.jobs < 1:
        p.error("--jobs must be 1 or more")
    if a.cmd == "dispatch" and not 0 < a.timeout <= MAX_RUN_SECONDS:
        p.error(f"--timeout must be a number of seconds above 0, up to {MAX_RUN_SECONDS}")
    if a.cmd == "dispatch" and a.loop is not None and not 0 < a.loop <= MAX_RUN_SECONDS:  # Python cannot sleep for any length either
        p.error(f"--loop must be a number of seconds above 0, up to {MAX_RUN_SECONDS}")
    if a.cmd in ("claim", "next", "beat") and not 0 < a.ttl <= MAX_SECONDS:  # nan and inf are no end at all
        p.error(f"--ttl must be a number of seconds above 0, up to {MAX_SECONDS}")
    if a.cmd == "add":
        a.to = list(dict.fromkeys(a.to or []))
        if len(a.to) > 1 and a.follow:
            p.error("--follow continues one agent's session, so it takes one --to")
    if a.cmd == "delete":
        if a.before and not (a.finished or a.all):
            p.error("--before goes with --finished or --all")
        if bool(a.ids) == (a.finished or a.all):
            p.error("give task IDs, or --finished or --all")
        try:
            a.before = parse_when(a.before) if a.before else None
        except ValueError as err:
            p.error(str(err))
    if a.cmd == "list":
        try:
            a.since = parse_when(a.since) if a.since else None
            a.until = parse_when(a.until, end=True) if a.until else None
        except ValueError as err:
            p.error(str(err))
        if a.since and a.until and a.since >= a.until:
            p.error("--since must be before --until")


def prepare_brief(a, p):
    """The brief for `add`: read --body-file, then fill its {KEY}s with --fill."""
    if a.body_file:
        try:
            a.body = sys.stdin.read() if a.body_file == "-" else Path(a.body_file).read_text(encoding="utf-8")
        except OSError as err:
            p.error(f"--body-file: {err}")
        a.body = a.body.strip()
        if not a.body:
            p.error("--body-file: the file is empty")
    if a.fill or a.body_file:
        fills = {}
        for item in a.fill:
            key, sep, value = item.partition("=")
            if not sep or not PLACEHOLDER.fullmatch("{" + key + "}"):
                p.error(f"--fill wants KEY=VALUE with KEY like PR_URL, not {item!r}")
            if value.startswith("@"):
                try:
                    value = Path(value[1:]).read_text(encoding="utf-8").strip()
                except OSError as err:
                    p.error(f"--fill {key}: {err}")
            fills[key] = value
        # Looked for in the brief as written, not in what was filled in: a value may hold braces of its own.
        left = sorted({m.group(1) for m in PLACEHOLDER.finditer(a.body)} - set(fills))
        a.body = PLACEHOLDER.sub(lambda m: fills.get(m.group(1), m.group(0)), a.body)
        if left:
            p.error("the brief still has " + ", ".join("{" + k + "}" for k in left) + "; fill each with --fill KEY=VALUE")


def main(argv=None):
    p = build_parser()
    a = p.parse_args(argv)
    check_args(a, p)
    if a.cmd == "add":
        prepare_brief(a, p)
    if a.home:
        os.environ["MINION_AGENTS_HOME"] = a.home
    paths.make_absolute()  # before anything is started: an agent runs in another folder and inherits these
    if paths.former_variables():
        sys.exit(f"refused: rename {', '.join(paths.former_variables())} to start with MINION_AGENTS_; "
                 f"names from the tool's former name ({paths.FORMER_APP}) are no longer read")
    moved, problems = paths.adopt_former_dirs()
    for old, new in moved:
        print(f"moved {old} to {new} (the tool's former name was {paths.FORMER_APP})", file=sys.stderr)
    for problem in problems:
        print(f"warning: {problem}", file=sys.stderr)
    if problems and a.cmd not in ("where", "doctor"):
        sys.exit(1)  # going on would start an empty board in the new folder, and the old one would never move
    a.run = os.environ.get(RUN_VAR)  # the task this command runs inside, when the dispatcher started it
    if a.run and a.cmd in PERSONS_CALL:
        sys.exit(f"refused: `{a.cmd}` is a person's call, and this command runs inside task {a.run}, "
                 f"started by the dispatcher")
    if a.cmd in PRE_BOARD:
        a.func(a)
        return
    conn = connect()
    try:
        a.func(a, conn)
    except ConfigError as err:
        sys.exit(str(err))  # a bad agents.json is refused with its message, not a crash
    finally:
        conn.close()  # now, not whenever the garbage collector gets to it: Windows cannot delete an open board


def need(ok, message):
    if not ok:
        sys.exit(f"refused: {message}")


def cmd_where(a):
    for label, path, why in paths.describe():
        print(f"{label:<7} {path}  ({why}){'' if path.exists() else '  [not created yet]'}")


def cmd_init(a):
    try:
        lines = init(a.agent, a.force)
    except ValueError as err:
        sys.exit(str(err))
    print("\n".join(lines))


def cmd_doctor(a):
    lines, errors = doctor()
    print("\n".join(lines))
    sys.exit(1 if errors else 0)


def cmd_agent(a):
    try:
        if a.action == "presets":
            for name, preset in presets().items():
                print(f"{name}\n    {preset.get('about', '')}")
        elif a.action == "add":
            if (a.command_edit or a.stdin) and not a.command:
                sys.exit("refused: --cmd-edit and --stdin go with --cmd")
            print("\n".join(add_agent(a.name, a.preset, a.command, a.command_edit, a.stdin, a.force, a.cwd, a.needs_cwd)))
        elif a.action == "remove":
            print("\n".join(remove_agent(a.name)))
            after_remove(a.name)
        else:
            lines, errors = edit_agents()
            print("\n".join(lines))
            sys.exit(1 if errors else 0)
    except (ValueError, OSError) as err:  # OSError: agents.json could not be read or written
        sys.exit(f"refused: {err}")


def after_remove(name):
    """An agent left agents.json: clear its rest row, and say which open tasks were for it.

    The agent is already removed, so a board that cannot be opened is a warning, not a failure.
    With no board yet there is nothing to check, and none is made.
    """
    if not paths.db_file().exists():
        return
    try:
        conn = connect()
        try:
            set_up(conn, name)
            rows = open_tasks(conn, name)
        finally:
            conn.close()
    except (sqlite3.Error, OSError) as err:
        print(f"warning: could not check the board for {name}'s open tasks: {err}", file=sys.stderr)
        return
    if rows:
        print(f"{len(rows)} open task{'s' * (len(rows) != 1)} for {name} now wait: take one with "
              f"`minion-agents next --as {name}`, or cancel those that are not running:", file=sys.stderr)
        for row in rows:
            print(f"  {row['id']}  {row['title']}", file=sys.stderr)


def cmd_add(a, conn):
    if a.run and a.until:  # the check runs as the person, outside any agent's limits
        sys.exit(f"refused: --until runs a command as you, which is a person's call, and this command runs inside task {a.run}, "
                 f"started by the dispatcher")
    cfg = load_config() if paths.agents_file().exists() else None  # no file yet: any folder goes
    roots, agents = (cfg.roots, cfg.agents) if cfg else ([], {})
    try:
        for to in a.to or [None]:  # the same answer for every agent of a fan-out, apart from needs_cwd
            folder = check_new_task(conn, to, a.strict, a.cwd, a.edit, a.commit, a.follow, roots, agents, a.model, a.after, a.until)
    except ValueError as err:
        sys.exit(f"refused: {err}")
    if a.run and (a.edit or a.commit):
        # An agent asked for an edit task: hold it for a person, and keep it to the folder the agent was given.
        own = get(conn, a.run)
        own_cwd = own["cwd"] if own else None
        need(own_cwd and folder and paths.inside(folder, own_cwd),
             f"an edit task added from inside task {a.run} must stay in that task's folder"
             + (f" ({own_cwd})" if own_cwd else ""))
        if not a.hold:
            a.hold = True
            print(f"held: an edit task added from inside task {a.run} waits for `minion-agents ok`", file=sys.stderr)
    try:
        if len(a.to) > 1:
            ids = fan_out(conn, a.title, a.body, a.to, cwd=folder, by=a.by, edit=a.edit, commit=a.commit, hold=a.hold,
                          model=a.model, after=a.after, until=a.until)
            print("\n".join(ids))
        else:
            ids = [add(conn, a.title, a.body, a.to[0] if a.to else None, a.strict, folder, a.by, a.edit, a.commit,
                      a.follow, a.hold, model=a.model, after=a.after, until=a.until)]
            print(ids[0])
        if not a.hold and any(get(conn, i)["held"] for i in ids):
            print("held: this program may not approve an edit task (it cannot write next to the board); "
                  "a person can, with `minion-agents ok`", file=sys.stderr)
    except ValueError as err:  # the task it follows was deleted since the check above
        sys.exit(f"refused: {err}")
    except OSError as err:
        sys.exit(f"refused: the --until check could not be kept next to the board: {err}")


def cmd_list(a, conn):
    tasks = list_tasks(conn, show_all=a.all, since=a.since, until=a.until)
    if a.json:
        print(json.dumps([dict(t) | {"status": shown_status(t)} for t in tasks], indent=2))
    id_width = max((len(t["id"]) for t in tasks), default=0)
    for t in [] if a.json else tasks:
        who = for_whom(t)
        level = level_of(t)
        print(f"{t['id']:<{id_width}}  {shown_status(t):<8} {who:<14} {level:<6} {t['title']}"
              + (f"  [{t['model']}]" if t["model"] else "")
              + (f"  (waiting {waiting_text(conn, t['id'])})" if shown_status(t) == "waiting" else ""))


def cmd_show(a, conn):
    task = get(conn, a.id)
    need(task, f"no task {a.id}")
    if a.json:
        events = [dict(e) for e in task_events(conn, a.id)]
        print(json.dumps(dict(task) | {"status": shown_status(task), "events": events,
                                        "checks": [dict(c) for c in checks_of(conn, a.id)]}, indent=2))
    else:
        print(render_task(conn, task))


def cmd_compare(a, conn):
    tasks = siblings(conn, a.id)
    need(tasks, f"no task {a.id}")
    if a.json:
        print(json.dumps([dict(t) | {"status": shown_status(t)} for t in tasks], indent=2))
    else:
        print(render_compare(tasks, shutil.get_terminal_size((100, 24)).columns))


def cmd_claim(a, conn):
    token = claim(conn, a.id, a.agent, a.ttl, a.steal)
    need(token, f"{a.id} is not free for {a.agent}")
    print(f"claimed {a.id} as {a.agent}, token {token}")


def cmd_next(a, conn):
    try:
        agents = load_config().agents
    except (ConfigError, OSError):
        agents = None  # no agents.json, or one that cannot be read: every name counts

    def could(name, task):
        return agents is None or name in agents and bool(command_for(agents[name], task)) \
            and bool(task["cwd"] or not agents[name].get("needs_cwd"))
    got = claim_next(conn, a.agent, a.ttl, could)
    need(got, f"no free task for {a.agent}")
    task = get(conn, got[0])
    need(task, f"{got[0]} was deleted right after you claimed it; run next again")
    print(render_task(conn, task))
    print(f"\ntoken: {got[1]}")


def cmd_note(a, conn):
    need(note(conn, a.id, a.agent, a.text), f"no task {a.id}")


def cmd_beat(a, conn):
    need(beat(conn, a.id, a.agent, a.ttl, a.token), f"{a.agent} does not hold {a.id}")


def cmd_done(a, conn):
    need(done(conn, a.id, a.agent, a.result, a.token), f"{a.agent} does not hold {a.id}")


def cmd_release(a, conn):
    need(release(conn, a.id, a.agent, a.reason, token=a.token), f"{a.agent} does not hold {a.id}")


def cmd_reopen(a, conn):
    need(reopen(conn, a.id), not_reopened(conn, a.id))


def cmd_cancel(a, conn):
    need(get(conn, a.id), f"no task {a.id}")
    running = shown_status(get(conn, a.id)) == "running"
    need(cancel(conn, a.id, a.by, a.reason, a.stop),
         f"{a.id} is running; `minion-agents cancel {a.id} --stop` stops it" if running and not a.stop
         else f"{a.id} is done or already cancelled")
    if running:
        print(f"cancelled {a.id}. If a dispatcher runs it, the agent is stopped within seconds; files it changed so far stay "
              "changed. If someone took it by hand, nothing is stopped: it is only off the board")


def cmd_delete(a, conn):
    ids = a.ids or pick_for_delete(conn, everything=a.all, before=a.before)
    gone, keep = plan_delete(conn, ids)
    rows = [row for row in (get(conn, task_id) for task_id in gone) if row is not None]  # one may vanish meanwhile
    gone = [row["id"] for row in rows]
    for task_id, why in keep.items():
        print(f"kept {task_id}: {why}", file=sys.stderr)
    if not gone:
        print("nothing to delete")
        if a.ids:
            sys.exit(1)  # named tasks that all stay are a refusal; an empty --finished or --all is not
        return
    for task in rows:
        print(f"{task['id']}  {shown_status(task):<9} {task['title']}")
    noun = "task" if len(gone) == 1 else "tasks"
    if a.dry_run:
        print(f"would delete {len(gone)} {noun}")
        return
    if not a.yes:
        need(sys.stdin.isatty(), "no terminal to ask in; add --yes to delete without asking")
        try:
            answer = input(f"Delete these {len(gone)} {noun} for good, with their events and run logs? [y/N] ")
        except EOFError:
            answer = ""  # input closed before an answer: that is a no
        if answer.strip().lower() not in ("y", "yes"):
            sys.exit("nothing deleted")
    gone, keep = delete(conn, gone, warn=lambda problem: print(f"warning: {problem}", file=sys.stderr))
    for task_id, why in keep.items():
        print(f"kept {task_id}: {why}", file=sys.stderr)  # claimed while we asked
    if not gone:
        sys.exit("refused: nothing deleted; every task was claimed or removed in the meantime")
    print(f"deleted {len(gone)} {'task' if len(gone) == 1 else 'tasks'}")


def cmd_ok(a, conn):
    need(get(conn, a.id), f"no task {a.id}")
    try:
        released = approve(conn, a.id, a.by)
    except ValueError as err:
        sys.exit(f"refused: {err}")
    except OSError as err:
        sys.exit(f"refused: the approval could not be kept next to the board: {err}")
    need(released, approved_text(conn, a.id, released))
    print(approved_text(conn, a.id, released))


def cmd_agents(a, conn):
    for name, spec in load_config().agents.items():
        row = agent_row(conn, name)
        state = "up" if is_up(conn, name) else f"down until {stamp(row['down_until'])}  {row['reason']}"
        print(f"{name:<10} {'read+edit' if spec.get('cmd_edit') else 'read only':<10} "
              f"parallel {spec.get('parallel', 1):<3} {state}")
        if a.expanded:
            for key in ("cmd", "cmd_edit", "cmd_resume", "cmd_edit_resume"):
                if spec.get(key):
                    print(f"  {key}: {shlex.join(spec[key])}")


def cmd_down(a, conn):
    need(a.name in load_config().agents, f"{a.name} is not an agent in agents.json; minion-agents agents lists the names")
    set_down(conn, a.name, a.minutes, a.reason)


def cmd_up(a, conn):
    # A rest row may outlive its agent in agents.json (removed, or an old typo): up clears it too.
    need(agent_row(conn, a.name) or a.name in load_config().agents,
         f"{a.name} is not an agent in agents.json and has no rest row; minion-agents agents lists the names")
    set_up(conn, a.name)


def cmd_dispatch(a, conn):
    try:
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # launchd stops us with SIGTERM: a clean stop, not a crash
    except ValueError:
        pass  # handlers can only be installed on the main thread; tests may call main from another
    if not a.loop:
        dispatch(conn, timeout=a.timeout, dry_run=a.dry_run, jobs=a.jobs, check_every=0)
        return
    with Loop(conn, secrets.token_hex(8)) as loop:
        while True:
            dispatch(conn, timeout=a.timeout, dry_run=a.dry_run, jobs=a.jobs, check_every=CHECK_EVERY, loop=loop)
            time.sleep(a.loop)


def cmd_status(a, conn):
    color = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
    print(render_status(conn, a.stale, shutil.get_terminal_size((120, 24)).columns, color))


def cmd_ui(a, conn):
    need(sys.stdout.isatty(), "ui needs a terminal; use status to print the board")
    from .tui import run_ui  # Textual is only needed here, so the other commands start without importing it
    run_ui(conn, a.stale)
