"""Plain-text views of the board, shared by list, show, status and the full-screen UI."""
import time
from collections import Counter

from .board import checks_of, meant_for, stopping, waiting_on
from .db import DONE, now, waiting_sql

def stamp(t):
    return time.strftime("%m-%d %H:%M:%S", time.localtime(t))


def parse_when(text, end=False):
    """'YYYY-MM-DD' or 'YYYY-MM-DD HH:MM' in local time -> seconds. A bare date means its start, or its end with end=True."""
    text = text.strip()
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try:
            parts = time.strptime(text, fmt)
        except ValueError:
            continue
        t = time.mktime(parts)
        return t + 86400 if end and fmt == "%Y-%m-%d" else t
    raise ValueError(f"{text!r} is not a date like 2026-10-07 or 2026-10-07 14:30")


def shown_status(task):
    if task["status"] == "ready" and task["held"]:
        return "held"
    if task["status"] == "ready" and "waiting" in task.keys() and task["waiting"]:
        return "waiting"  # a dependency that is cancelled or blocked keeps it here too: it is stuck, and show says on what
    expired = task["status"] == "running" and task["claim_expires"] < now()
    return "expired" if expired else task["status"]


def not_reopened(conn, task_id):
    """Why reopen left a task alone."""
    seconds = stopping(conn, task_id)
    return f"{task_id} is being stopped; try again in {seconds:.0f} s" if seconds else f"{task_id} is not blocked, done or cancelled"


def waiting_text(conn, task_id):
    """'on t_a, t_b (cancelled)': the tasks this one still waits on, with the status of any that is not ready. Empty if none."""
    items = [i if s == "ready" else f"{i} ({s})" for i, s in waiting_on(conn, task_id)]
    pending = conn.execute("SELECT COUNT(*) FROM task_checks WHERE task_id = ? AND passed_at IS NULL",
                           (task_id,)).fetchone()[0]
    if pending:
        items.append(f"{pending} check{'s' * (pending != 1)}")
    return "on " + ", ".join(items) if items else ""


def approved_text(conn, task_id, released):
    """What `ok` did, for the command line and the UI. `released` is what approve() returned."""
    if not released:
        return f"{task_id} is not held and waits on no check"
    pending = sum(1 for check in checks_of(conn, task_id) if not check["passed_at"])
    if pending:
        return (f"approved {task_id}; still waiting on {pending} check{'s' * (pending != 1)} "
                f"(approve it again to pass {'them' if pending != 1 else 'it'} by hand)")
    return f"approved {task_id}; the next dispatch may run it"


def task_events(conn, task_id):
    """Every event on a task, oldest first."""
    return conn.execute("SELECT * FROM events WHERE task_id = ? ORDER BY id", (task_id,)).fetchall()


def level_of(task):
    """What the agent may do: read, edit, or commit (edit, and the dispatcher commits the changes)."""
    return "commit" if task["commit_changes"] else "edit" if task["edit"] else "read"


def holder_of(task):
    """Who holds the task, or who it is for: the claim holder, else the assignee, else anyone."""
    return task["claimed_by"] or task["assignee"] or "anyone"


def for_whom(task):
    """Who a board row or list line names: the claim holder while running, else the assignee, else anyone."""
    return task["claimed_by"] if task["status"] == "running" else (task["assignee"] or "anyone")


def event_text(event):
    """The event's text, blank for a done event: the result is shown on its own."""
    return "" if event["kind"] == DONE else event["text"]


def first_for(conn, task):
    """What show says of a task that names no agent: anyone, or first the agent that ran the task it follows."""
    first = meant_for(conn, task) if task["status"] == "ready" else None
    return f"{first}, which ran {task['follows']}; anyone if it cannot" if first else "anyone"


def render_task(conn, task):
    """One task with its events, as text. show and next print it."""
    level = level_of(task)
    may = "read only" if level == "read" else "edit files in its folder"
    lines = [f"{task['id']}  {task['title']}",
             f"  status:   {shown_status(task)}" + (f" (held by {task['claimed_by']})" if task["status"] == "running" else ""),
             f"  for:      {task['assignee'] or first_for(conn, task)}{' (strict)' if task['strict'] else ''}"
             + (f", model {task['model']}" if task["model"] else ""),
             f"  may:      {may}{'; the dispatcher commits the changes' if level == 'commit' else ''}",
             f"  folder:   {task['cwd'] or '-'}"]
    if task["follows"]:
        lines.append(f"  follows:  {task['follows']}")
    if waiting_text(conn, task["id"]):
        lines.append(f"  waiting:  {waiting_text(conn, task['id'])}; it runs when all of them are done")
    for check in checks_of(conn, task["id"]):
        if check["passed_at"]:
            how = f"passed {ago(now() - check['passed_at'])} ago"
        elif check["last_run_at"] is None:
            how = "not run yet"
        else:
            how = f"exit {check['last_exit']}, {ago(now() - check['last_run_at'])} ago"
        lines.append(f"  until:    {check['cmd']} ({how})" + (f": {check['last_line']}" if check["last_line"] and not check["passed_at"] else ""))
    if task["fanout"]:
        lines.append(f"  fan-out:  {task['fanout']}; `minion-agents compare {task['id']}` shows every answer")
    lines.append(f"  attempts: {task['attempts']}")
    if task["status"] == "ready" and task["held"]:
        lines.append(f"  held:     waiting for approval; `minion-agents ok {task['id']}` lets it run")
    if task["body"]:
        lines += ["", task["body"]]
    if task["result"] is not None:
        lines += ["", "Result:", task["result"]]
    lines += ["", "Events:"]
    for e in task_events(conn, task["id"]):
        lines.append(f"  {stamp(e['at'])}  {e['agent']:<14} {e['kind']:<9} {event_text(e)}")
    return "\n".join(lines)


def render_compare(tasks, width=100):
    """The tasks of one fan-out group, one under another: who answered, how far it got, and the answer."""
    lines = [f"{tasks[0]['title']}  ({len(tasks)} task{'s' * (len(tasks) != 1)})"]
    for task in tasks:
        who = holder_of(task)
        lines += ["", "=" * width, f"{task['id']}  {who}  {shown_status(task)}"
                  + (f"  {task['attempts']} failed attempt{'s' * (task['attempts'] != 1)}" if task["attempts"] else ""),
                  "=" * width, task["result"] if task["result"] is not None else "(no result yet)"]
    return "\n".join(lines)


def ago(seconds):
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    return f"{seconds // 3600}h{seconds % 3600 // 60:02d}m"


def row_cells(task, state, t):
    """(who, level, time since the last event, claim time left) for one row of the board."""
    who = for_whom(task)
    level = level_of(task)
    left = f"{ago(task['claim_expires'] - t)} left" if task["status"] == "running" and state != "expired" else ""
    return who, level, f"{ago(t - task['last_at'])} ago", left


STATE_ORDER = ["STALE", "running", "expired", "ready", "waiting", "held", "blocked", "done", "cancelled"]
CHIP_ORDER = ["running", "STALE"] + STATE_ORDER[2:]  # UI chips put running first; the status summary keeps STATE_ORDER
FINISHED = "('done', 'cancelled')"  # statuses that leave the open list


def list_tasks(conn, show_all=False, since=None, until=None):
    """The tasks `list` shows: open ones, or every task with show_all or a date range, oldest first."""
    clauses, params = [], {}
    if not (show_all or since or until):
        clauses.append(f"status NOT IN {FINISHED}")
    if since:
        clauses.append("updated_at >= :since"); params["since"] = since
    if until:
        clauses.append("updated_at < :until"); params["until"] = until
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return conn.execute(f"SELECT *, {waiting_sql()} AS waiting FROM tasks {where} ORDER BY created_at, rowid",
                        params).fetchall()


def board_view(conn, stale_min=15, show_all=False):
    """(now, [(task, state, row text without the title)], summary) for status and ui.

    Shows open tasks and tasks finished in the last hour, or every task with show_all.
    """
    t = now()
    where = "" if show_all else f"WHERE status NOT IN {FINISHED} OR updated_at > :since"
    tasks = conn.execute(
        "SELECT t.*, (SELECT MAX(at) FROM events e WHERE e.task_id = t.id) AS last_at, "
        f"{waiting_sql('t')} AS waiting FROM tasks t "
        f"{where} ORDER BY status IN {FINISHED}, created_at, rowid", {"since": t - 3600}).fetchall()
    id_width = max((len(task["id"]) for task in tasks), default=0)  # old and new IDs differ in length
    counts, rows = {}, []
    for task in tasks:
        state = shown_status(task)
        if state == "running" and t - task["last_at"] > stale_min * 60:
            state = "STALE"  # holds a claim but has said nothing for a while
        counts[state] = counts.get(state, 0) + 1
        who, level, last, left = row_cells(task, state, t)
        head = f"{task['id']:<{id_width}}  {state:<8} {who:<14} {level:<6} {last:<9} {left:<9} "
        rows.append((task, state, head))
    recent = "" if show_all else " in the last hour"
    summary = ", ".join(f"{counts[k]} {k.lower() if k not in ('done', 'cancelled') else k + recent}"
                        for k in STATE_ORDER if k in counts)
    return t, rows, summary or "board is empty"


def latest_events(conn, task_id, limit=None):
    """(the latest events of one task, newest first, total count). limit=None takes all of them."""
    rows = conn.execute("SELECT * FROM events WHERE task_id = ? ORDER BY id DESC LIMIT ?",
                        (task_id, -1 if limit is None else limit)).fetchall()
    total = conn.execute("SELECT COUNT(*) FROM events WHERE task_id = ?", (task_id,)).fetchone()[0]
    return rows, total


def recent_events(conn, limit=5, width=100):
    lines = []
    for e in reversed(conn.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()):
        text = " ".join(event_text(e).split())
        lines.append(f"  {time.strftime('%H:%M', time.localtime(e['at']))} {e['task_id']} {e['agent']} {e['kind']} {text}"[:width])
    return lines


def render_status(conn, stale_min=15, width=100, color=False):
    """The board as text: open tasks, tasks done in the last hour, resting agents, latest events."""
    paint = {"running": "36", "ready": "0", "waiting": "34", "held": "35", "blocked": "31", "expired": "33", "STALE": "33;1", "done": "32",
             "cancelled": "2"}

    def colored(text, key):
        return f"\033[{paint.get(key, '0')}m{text}\033[0m" if color else text

    t, rows, summary = board_view(conn, stale_min)
    lines = [f"minion-agents  {time.strftime('%H:%M:%S', time.localtime(t))}  {summary}", ""]
    lines += [colored(head + task["title"][:max(10, width - len(head))], state) for task, state, head in rows]
    lines += [] if rows else ["no open tasks"]
    resting = conn.execute("SELECT * FROM agents WHERE down_until > ? ORDER BY name", (t,)).fetchall()
    if resting:
        lines += ["", "resting: " + "; ".join(
            f"{r['name']} for {ago(r['down_until'] - t)} ({r['reason'][:40]})" for r in resting)]
    events = recent_events(conn, 5, width)
    if events:
        lines += ["", "latest:"] + events
    if any(state == "STALE" for _, state, _ in rows):
        lines += ["", f"STALE = running, but no event for over {stale_min} min. Check it with: minion-agents show <id>"]
    if any(state == "held" for _, state, _ in rows):
        lines += ["", "held = waiting for approval. Let it run with: minion-agents ok <id>"]
    return "\n".join(lines)


def agent_status(conn, agents, rows):
    """[{name, up, running, parallel, left, reason}] for each agent: runs going, and how long a resting one has left."""
    t = now()
    running = Counter(task["claimed_by"] for task, state, _ in rows if state in ("running", "STALE"))
    resting = {r["name"]: r for r in conn.execute("SELECT * FROM agents WHERE down_until > ?", (t,))}
    return [{"name": name, "up": name not in resting, "running": running[name], "parallel": spec.get("parallel", 1),
             "left": ago(resting[name]["down_until"] - t) if name in resting else "",
             "reason": resting[name]["reason"] if name in resting else ""}
            for name, spec in agents.items()]
