"""Tasks and events: add, claim, note, beat, done, release, reopen, cancel, delete."""
import contextlib
import hashlib
import os
import secrets
import shutil
import sqlite3

from . import approvals, checks, paths
from .agents import outside_roots, uses_model
from .db import APPROVED, BEAT, CANCELLED, CLAIMABLE, CLAIMED, CREATED, DONE, FAILED, FAILED_BEFORE_REOPEN, FAN_OUT, HELD, \
    LIMITED, NOTE, RELEASED, REOPENED, RUN, SESSION, board_dir, get, log, now, tx, waiting_sql
from .limits import MAX_SECONDS

ME = os.environ.get("MINION_AGENTS_AGENT", "human")

ID_ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyz"
ID_EPOCH = 1767225600  # 2026-01-01 00:00 UTC; six base-36 digits of seconds last until about 2095


def new_task_id(t=None):
    """'t_' + seconds since ID_EPOCH in six base-36 digits + four random base-36 digits.

    IDs sort by creation time as text, and two can only match when both tasks
    are made in the same second and draw the same four random digits.
    """
    n, stamp = max(0, int(now() if t is None else t) - ID_EPOCH), ""
    for _ in range(6):
        n, r = divmod(n, 36)
        stamp = ID_ALPHABET[r] + stamp
    return "t_" + stamp + "".join(secrets.choice(ID_ALPHABET) for _ in range(4))


def check_new_task(conn, to=None, strict=False, cwd=None, edit=False, commit=False, follows=None, roots=(), agents=None,
                   model=None, after=(), until=()):
    """The rules for a new task, checked here so the CLI and the UI form cannot drift apart. Raises ValueError.

    Returns the folder to store: ~ expanded and absolute, so a relative folder
    means where the task was added, not where the dispatcher happens to run.
    A follow-up with no folder of its own inherits the earlier task's, and goes
    to the agent that ran it unless told otherwise. An edit follow-up to a task
    that had no folder must name one: the earlier run may have been in its
    agent's usual folder, which an edit task never starts in.
    `agents` is agents.json's agents, when there is one: a task sent to an agent
    with "needs_cwd" must have a folder.
    A task with a model stays with one agent, since model names differ from program to program: it needs
    --to (or a follow-up's agent), and that agent must have a {model} word in its commands. A follow-up
    keeps the earlier task's model unless given another or sent to another agent.
    Each task in `after` must exist and not be cancelled, since a cancelled task is never done.
    """
    check_after(conn, after)
    check_until(until)
    if strict and not (to or follows):
        raise ValueError("strict needs an agent")
    edit = edit or commit
    if edit and not (cwd or follows):
        raise ValueError("an edit task needs a folder")
    if follows:
        earlier = get(conn, follows)
        if earlier is None:
            raise ValueError(f"no task {follows}")
        cwd = cwd or earlier["cwd"]
        to = to or follow_agent(conn, follows, earlier)
        model = model or follow_model(earlier, to)
        if edit and not cwd:
            raise ValueError(f"an edit task needs a folder, and {follows} has none to continue in; add it with --cwd")
    if model and model.startswith("-"):
        raise ValueError(f"{model!r} is an option, not a model")  # it becomes a word of the agent's command
    if model and not to:
        raise ValueError("a task with a model needs --to: model names differ from program to program")
    if model and agents and not uses_model(agents.get(to) or {}):
        raise ValueError(f"{to} has no {{model}} in its commands, so it cannot run the model a task names")
    if cwd:
        cwd = os.path.abspath(os.path.expanduser(cwd))
        if edit:
            why = outside_roots(cwd, roots)
            if why:
                raise ValueError(why)
    elif to and (agents or {}).get(to, {}).get("needs_cwd"):
        raise ValueError(f"{to} only takes a task with a folder; add it with --cwd")
    return cwd


def check_after(conn, after):
    """The tasks a new one waits on, without repeats. Raises ValueError for one that is missing or cancelled.

    No cycle can form: a task can only name tasks that already exist, and it
    does not exist yet. A blocked task is accepted, since `reopen` can revive it.
    """
    after = list(dict.fromkeys(after or []))
    for dep_id in after:
        dep = get(conn, dep_id)
        if dep is None:
            raise ValueError(f"no task {dep_id}")
        if dep["status"] == "cancelled":
            raise ValueError(f"{dep_id} is cancelled, so it will never be done; reopen it first or wait on another task")
    return after


def check_until(until):
    """The checks a new task waits on, without repeats. Raises ValueError for a blank one."""
    checks = [c.strip() for c in until or []]
    if not all(checks):
        raise ValueError("--until needs a command")
    return list(dict.fromkeys(checks))


def checks_of(conn, task_id):
    """The task's --until checks, in the order they were given."""
    return conn.execute("SELECT * FROM task_checks WHERE task_id = ? ORDER BY rowid", (task_id,)).fetchall()


def waiting_on(conn, task_id):
    """[(task ID, its status)] for each task this one still waits on, in the order they were named."""
    return [(r["id"], r["status"]) for r in conn.execute(
        "SELECT a.id, a.status FROM task_deps d JOIN tasks a ON a.id = d.after_id "
        "WHERE d.task_id = ? AND a.status != 'done' ORDER BY d.rowid", (task_id,))]


def follow_agent(conn, follows, earlier):
    """The agent a follow-up goes to when none is named: the one that last ran the earlier task."""
    return last_session(conn, follows)[0] or earlier["claimed_by"] or earlier["assignee"]


def meant_for(conn, task):
    """The agent a task is for first, or None for anyone.

    A follow-up added before the earlier task ran, when that one was for anyone, names no agent: nobody knew
    yet who would run it. Once it is done, the follow-up is for the agent the dispatcher ran it with, which has the
    session, unless that agent rests or has failed the follow-up (a strict one waits for it). The task itself is not changed, since its
    approval covers what it says.
    """
    if task["assignee"] or not task["follows"]:
        return task["assignee"]
    row = conn.execute(
        "SELECT claimed_by FROM tasks t WHERE id = :earlier AND status = 'done' "
        "AND EXISTS (SELECT 1 FROM events WHERE task_id = t.id AND agent = t.claimed_by AND kind = :run) "
        "AND (:strict OR NOT EXISTS (SELECT 1 FROM events WHERE task_id = :id AND agent = t.claimed_by AND kind = :failed) "
        "AND NOT EXISTS (SELECT 1 FROM agents WHERE name = t.claimed_by AND down_until > :now))",
        {"earlier": task["follows"], "id": task["id"], "run": RUN, "failed": FAILED, "now": now(),
         "strict": task["strict"]}).fetchone()
    return row["claimed_by"] if row else None


def follow_model(earlier, to):
    """The model a follow-up keeps: the earlier task's, when it goes to the agent that model was named for."""
    return earlier["model"] if to == earlier["assignee"] else None


def _insert(conn, title, body="", to=None, strict=False, cwd=None, by=ME, edit=False, commit=False, follows=None,
            hold=False, fanout=None, model=None, after=None, until=None):
    """One task and its created event, with no transaction of its own: the caller commits. Raises OSError when
    an --until check could not be kept (see checks.py).

    `add` uses it alone; `fan_out` uses it for every task of a group inside one
    transaction, so no task is ever on the board without its group.
    """
    edit = edit or commit  # committing the changes only makes sense if the agent may make them
    until = check_until(until)
    after = check_after(conn, after)  # again, inside the transaction: a task may have been cancelled or deleted since
    if follows:
        earlier = get(conn, follows)
        if earlier is None:
            raise ValueError(f"no task {follows}")
        # Continue with the agent that last ran the earlier task, in the same folder, unless told otherwise.
        to = to or follow_agent(conn, follows, earlier)
        cwd = cwd or earlier["cwd"]
        model = model or follow_model(earlier, to)
    strict = strict or bool(model)  # another agent would not know the model's name
    level = "edit, commit" if commit else "edit" if edit else "read-only"
    for attempt in range(5):
        t = now()
        task_id = new_task_id(t)
        try:
            conn.execute(
                "INSERT INTO tasks (id, title, body, cwd, assignee, strict, edit, commit_changes, follows, held, "
                "fanout, model, created_by, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (task_id, title, body, cwd, to, int(strict), int(edit), int(commit), follows, int(hold), fanout,
                 model, by, t, t),
            )
            conn.executemany("INSERT INTO task_deps (task_id, after_id) VALUES (?, ?)",
                             [(task_id, dep_id) for dep_id in after])
            conn.executemany("INSERT INTO task_checks (task_id, cmd) VALUES (?, ?)", [(task_id, cmd) for cmd in until])
            for cmd in until:  # no task without it: a check the dispatcher may not run would wait for ever
                checks.allow(board_dir(conn), task_id, cmd, cwd)
            if hold:
                with contextlib.suppress(OSError):  # an agent's own draft: held all the same, and a person reads it first
                    approvals.hold(board_dir(conn), get(conn, task_id))
            log(conn, task_id, by, CREATED, f"to={to or 'anyone'}{' (strict)' if strict else ''}"
                f"{f', model {model}' if model else ''}, {level}"
                f"{f', follows {follows}' if follows else ''}{', after ' + ', '.join(after) if after else ''}"
                f"{', held for approval' if hold else ''}")
            if edit or commit:
                if not hold:
                    _allow_or_hold(conn, task_id)
            return task_id
        except sqlite3.IntegrityError as err:
            if "tasks.id" not in str(err) or attempt == 4:
                raise  # draw again only for an ID clash; five in a row means something else is wrong


def add(conn, title, body="", to=None, strict=False, cwd=None, by=ME, edit=False, commit=False, follows=None,
        hold=False, fanout=None, model=None, after=None, until=None):
    with tx(conn):
        return _insert(conn, title, body, to, strict, cwd, by, edit, commit, follows, hold, fanout, model, after, until)


def _check_ttl(ttl):
    if not 0 < ttl <= MAX_SECONDS:  # also nan, which SQLite keeps as NULL: a claim without an end cannot be shown
        raise ValueError(f"ttl must be a number of seconds above 0, up to {MAX_SECONDS}, not {ttl!r}")


def claim(conn, task_id, agent, ttl=900, steal=False, task=None):
    """Take a task. Only one caller can win; an expired claim counts as free.

    Returns a token for this claim, or None if the claim was lost. A task that needs an approval and has none
    is put on hold instead (see approvals.py). `task` is the row the caller will act on, when it read one
    before: the approval must cover that text, whatever the board says by now.
    """
    _check_ttl(ttl)
    t, token = now(), secrets.token_hex(8)
    with tx(conn):
        task = task or get(conn, task_id)
        won = conn.execute(
            "UPDATE tasks SET status = 'running', claimed_by = :agent, claim_expires = :exp, claim_token = :token, updated_at = :now "
            f"WHERE id = :id AND {CLAIMABLE} AND (assignee IS NULL OR assignee = :agent OR :steal)",
            {"agent": agent, "exp": t + ttl, "token": token, "now": t, "id": task_id, "steal": int(steal)},
        ).rowcount == 1
        if won and not approvals.take(board_dir(conn), task, t + ttl):
            won = False
            conn.execute("UPDATE tasks SET status = 'ready', claimed_by = NULL, claim_expires = NULL, claim_token = NULL, "
                         "held = 1 WHERE id = ?", (task_id,))
            log(conn, task_id, agent, HELD, "nobody approved this task as it is now")
        if won:
            log(conn, task_id, agent, CLAIMED, f"for {ttl:g}s")
    return token if won else None


def claim_next(conn, agent, ttl=900, could=None):
    """Claim the oldest free task for this agent or anyone. Returns (id, token) or None.

    A follow-up is left to the agent that ran the earlier task, unless could(agent, task) says that
    it could not.
    """
    rows = conn.execute(
        f"SELECT * FROM tasks WHERE {CLAIMABLE} AND (assignee IS NULL OR assignee = :agent) "
        "ORDER BY created_at, rowid",
        {"now": now(), "agent": agent},
    ).fetchall()
    for row in rows:
        first = meant_for(conn, row)
        if first not in (None, agent) and (could is None or could(first, row)):
            continue
        token = claim(conn, row["id"], agent, ttl)
        if token:
            return row["id"], token
    return None


def note(conn, task_id, agent, text):
    """Leave a note on a task. Returns False when there is no such task."""
    with tx(conn):
        return log(conn, task_id, agent, NOTE, text)


def _owned(conn, task_id, agent, sets, params, kind, text, token=None):
    """Change a task only while `agent` still holds it, and with a token, only under that claim."""
    with tx(conn):
        ok = conn.execute(
            f"UPDATE tasks SET {sets}, updated_at = ? WHERE id = ? AND status = 'running' AND claimed_by = ? "
            "AND (? IS NULL OR claim_token = ?)",
            (*params, now(), task_id, agent, token, token),
        ).rowcount == 1
        if ok:
            log(conn, task_id, agent, kind, text)
    return ok


def beat(conn, task_id, agent, ttl=900, token=None):
    _check_ttl(ttl)
    until = now() + ttl
    ok = _owned(conn, task_id, agent, "claim_expires = ?", (until,), BEAT, f"for {ttl:g}s", token)
    if ok:
        approvals.extend(board_dir(conn), task_id, until)
    return ok


def done(conn, task_id, agent, result, token=None):
    sets = "status = 'done', result = ?, claim_expires = NULL"
    ok = _owned(conn, task_id, agent, sets, (result,), DONE, result, token)
    if ok:
        approvals.forget(board_dir(conn), task_id)  # an approval is for one result
    return ok


def release(conn, task_id, agent, reason="", kind=RELEASED, token=None):
    """Hand a task back. kind='failed' also counts as an attempt."""
    sets = "status = 'ready', claimed_by = NULL, claim_expires = NULL, attempts = attempts + ?"
    ok = _owned(conn, task_id, agent, sets, (int(kind == FAILED),), kind, reason, token)
    if ok:
        approvals.give_back(board_dir(conn), task_id)
    return ok


def fan_out(conn, title, body, agents, **kw):
    """One strict task per agent, all with the same brief, grouped so `compare` can show them side by side.

    Returns the task IDs in the agents' order. The group is named after the first task.
    """
    ids = []
    with tx(conn):
        for agent in agents:
            task_id = _insert(conn, title, body, to=agent, strict=True, fanout=ids[0] if ids else None, **kw)
            ids.append(task_id)
        # The group is named after the first task, whose ID was drawn first. All of this commits at once,
        # so a running dispatcher never sees a task of the group without its fanout, and a crash leaves none of it.
        conn.execute("UPDATE tasks SET fanout = ? WHERE id = ?", (ids[0], ids[0]))
        for task_id in ids:
            log(conn, task_id, kw.get("by", ME), FAN_OUT, "with " + ", ".join(i for i in ids if i != task_id))
    return ids


def siblings(conn, task_id):
    """Every task in the fan-out group this task belongs to, oldest first; just the task when it has no group."""
    task = get(conn, task_id)
    if task is None:
        return []
    if not task["fanout"]:
        return [task]
    return conn.execute(f"SELECT *, {waiting_sql()} AS waiting FROM tasks WHERE fanout = ? ORDER BY created_at, rowid",
                        (task["fanout"],)).fetchall()


def brief_hash(task):
    """A short fingerprint of a task's title and brief, so an approval says what text it covered."""
    return hashlib.sha256(f"{task['title']}\n{task['body']}".encode()).hexdigest()[:12]


def _allow_or_hold(conn, task_id):
    """Let a task run, or put it on hold when the approval cannot be kept: whoever asked is not trusted with that."""
    try:
        _allow(conn, get(conn, task_id))
    except OSError:
        conn.execute("UPDATE tasks SET held = 1 WHERE id = ?", (task_id,))
        log(conn, task_id, ME, HELD, "the approval could not be kept next to the board; a person can give it")


def _allow(conn, task):
    """Let a task run as it is now. Raises OSError where this program may not keep the approval."""
    if approvals.needed(task):
        approvals.grant(board_dir(conn), task)
    else:
        approvals.forget(board_dir(conn), task["id"])


def approve(conn, task_id, by=ME):
    """Lift a task's hold or, when it is not held, pass its pending --until checks by hand.

    One at a time: approving the brief of a held task does not say that what it waits for has happened.
    Returns "hold" or "checks" for what was released, or None if the task had neither. Raises ValueError when
    the text is not the one that was added, and OSError when the approval cannot be kept next to the board.
    """
    with tx(conn):
        task = get(conn, task_id)
        t = now()
        if conn.execute("UPDATE tasks SET held = 0, updated_at = ? WHERE id = ? AND held = 1",
                        (t, task_id)).rowcount == 1:
            if approvals.changed(board_dir(conn), task):
                raise ValueError(f"{task_id} changed since it was added; read it again, then cancel it and add it anew")
            _allow(conn, task)
            log(conn, task_id, by, APPROVED, f"brief {brief_hash(task)}")
            return "hold"
        passed = conn.execute("UPDATE task_checks SET passed_at = ? WHERE task_id = ? AND passed_at IS NULL",
                              (t, task_id)).rowcount
        if passed:
            log(conn, task_id, by, APPROVED, f"brief {brief_hash(task)}, {passed} check{'s' * (passed != 1)} released by hand")
            return "checks"
    return None


STOPPING = 10  # seconds a dispatcher has to stop the run of a cancelled task


def cancel(conn, task_id, by=ME, reason="", stop=False):
    """Take a task off the board for good: from ready (held or not), blocked, or a run whose claim expired.

    A task someone is running, a done task and a cancelled task are left alone. `reopen` undoes it.
    With `stop`, a task someone is running is taken off too: the dispatcher that runs it sees that, and stops the run.
    That takes a moment, so the task cannot be reopened for STOPPING seconds: a new run must not meet the old one.
    """
    with tx(conn):
        ok = conn.execute(
            "UPDATE tasks SET status = 'cancelled', claimed_by = NULL, held = 0, "
            "claim_expires = CASE WHEN status = 'running' AND claim_expires >= :now THEN :now + :stopping END, "
            "updated_at = :now WHERE id = :id AND (status IN ('ready', 'blocked') "
            "OR (status = 'running' AND (claim_expires < :now OR :stop)))",
            {"now": now(), "id": task_id, "stop": int(stop), "stopping": STOPPING},
        ).rowcount == 1
        if ok:
            approvals.forget(board_dir(conn), task_id)
            log(conn, task_id, by, CANCELLED, reason)
    return ok


def last_claim(conn, task_id):
    """The number of the event of a task's latest claim; whatever happens to the task later has a higher one."""
    return conn.execute("SELECT max(id) FROM events WHERE task_id = ? AND kind = ?", (task_id, CLAIMED)).fetchone()[0] or 0


def stopping(conn, task_id):
    """Seconds until a task cancelled while it ran can be reopened; 0 when it can be now."""
    task = get(conn, task_id)
    return max(0, (task["claim_expires"] or 0) - now()) if task is not None and task["status"] == "cancelled" else 0


def called_off(conn, task_id, since):
    """Whether a task was cancelled after event `since`, also when it was reopened meanwhile, or is gone altogether."""
    return get(conn, task_id) is None or conn.execute(
        "SELECT 1 FROM events WHERE task_id = ? AND kind = ? AND id > ?", (task_id, CANCELLED, since)).fetchone() is not None


def reopen(conn, task_id, by=ME):
    with tx(conn):
        ok = conn.execute(
            "UPDATE tasks SET status = 'ready', claimed_by = NULL, claim_expires = NULL, attempts = 0, "
            "updated_at = :now WHERE id = :id AND (status IN ('blocked', 'done') "
            "OR (status = 'cancelled' AND (claim_expires IS NULL OR claim_expires < :now)))",
            {"now": now(), "id": task_id},
        ).rowcount == 1
        if ok:
            # Forget earlier failures so every agent may try again.
            conn.execute("UPDATE events SET kind = ? WHERE task_id = ? AND kind = ?",
                         (FAILED_BEFORE_REOPEN, task_id, FAILED))
            log(conn, task_id, by, REOPENED)
            _allow_or_hold(conn, task_id)
    return ok


def pick_for_delete(conn, everything=False, before=None):
    """IDs of the tasks `delete --finished` (done and cancelled) or `delete --all` would take, oldest first.

    With `before`, only tasks last changed before that time.
    """
    clauses, params = [], {}
    if not everything:
        clauses.append("status IN ('done', 'cancelled')")
    if before is not None:
        clauses.append("updated_at < :before"); params["before"] = before
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return [r["id"] for r in conn.execute(f"SELECT id FROM tasks {where} ORDER BY created_at, rowid", params)]


def plan_delete(conn, task_ids):
    """(IDs that may go, {ID: why it stays}) for a delete of `task_ids`. Changes nothing.

    A task someone is running stays (one whose claim ran out may go, as with cancel).
    So does a task that a kept task follows, because a follow-up shows its earlier
    task's result: to delete a follow chain, name every task in it. A task that a
    kept task waits on (`--after`) stays too, for the same reason: name both.
    """
    t, keep, wanted = now(), {}, {}
    for task_id in dict.fromkeys(task_ids):
        task = get(conn, task_id)
        if task is None:
            keep[task_id] = "no such task"
        elif task["status"] == "running" and (task["claim_expires"] or 0) >= t:
            keep[task_id] = f"running ({task['claimed_by']})"
        else:
            wanted[task_id] = task
    changed = True
    while changed:  # dropping one task can make the task it follows stay too
        changed = False
        for task_id in list(wanted):
            for how, sql in (("follows", "SELECT id FROM tasks WHERE follows = ? ORDER BY created_at, rowid"),
                             ("waits on", "SELECT task_id AS id FROM task_deps WHERE after_id = ? ORDER BY rowid")):
                staying = [r["id"] for r in conn.execute(sql, (task_id,)) if r["id"] not in wanted]
                if staying:
                    keep[task_id] = f"{staying[0]} {how} it"
                    del wanted[task_id]
                    changed = True
                    break
    return list(wanted), keep


def remove_run_logs(board, task_id):
    """Remove `runs/<task_id>` next to the board. Returns None, or why it could not be removed.

    A folder that is not there is fine. Anything else (permissions, a file in
    its place) is reported, so nobody is told the logs are gone when they are not.
    """
    if not paths.is_plain_name(task_id):
        return f"{task_id!r} is not a plain task ID; its run logs were left alone"
    if (board / "runs").is_symlink():  # an agent may write there: what it points at is not ours to remove
        return f"{board / 'runs'} is a link; the run logs of {task_id} were left alone"
    try:
        shutil.rmtree(board / "runs" / task_id)
    except FileNotFoundError:
        pass
    except OSError as err:
        return f"run logs of {task_id} not removed: {err}"
    return None


def delete(conn, task_ids, warn=None):
    """Remove tasks for good: the task, its events and its run logs. Returns (deleted IDs, {ID: why it stays}).

    The plan is made again inside the transaction, so a task claimed since the
    caller looked is kept. `warn(text)` hears about run logs that could not be
    removed; the tasks are deleted either way. There is no undo.
    """
    with tx(conn):
        gone, keep = plan_delete(conn, task_ids)
        old_checks = [(c["task_id"], c["cmd"], get(conn, task_id)["cwd"]) for task_id in gone for c in checks_of(conn, task_id)]
        for task_id in gone:
            conn.execute("DELETE FROM events WHERE task_id = ?", (task_id,))
            conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
            conn.execute("DELETE FROM task_deps WHERE task_id = ? OR after_id = ?", (task_id, task_id))
            conn.execute("DELETE FROM task_checks WHERE task_id = ?", (task_id,))
    board = board_dir(conn)
    for check in old_checks:
        checks.forget(board, *check)
    for task_id in gone:
        approvals.forget(board, task_id)
        problem = remove_run_logs(board, task_id)
        if problem and warn:
            warn(problem)
    return gone, keep


def last_session(conn, task_id, agent=None):
    """(agent, session ID) of the latest run on a task that left one, or (None, None)."""
    row = conn.execute(
        "SELECT agent, text FROM events WHERE task_id = ? AND kind = ? AND (? IS NULL OR agent = ?) "
        "ORDER BY id DESC LIMIT 1", (task_id, SESSION, agent, agent)).fetchone()
    return (row["agent"], row["text"]) if row else (None, None)


def failed_agents(conn, task_id):
    """The agents that have failed this task, so a rerouted task does not go back to them."""
    return {r["agent"] for r in conn.execute(
        "SELECT agent FROM events WHERE task_id = ? AND kind = ?", (task_id, FAILED))}


def attempt_number(conn, task_id):
    """How many claims this task has had, for naming the next run's trace."""
    return conn.execute("SELECT count(*) FROM events WHERE task_id = ? AND kind = ?",
                        (task_id, CLAIMED)).fetchone()[0]


def notes_for_prompt(conn, task_id):
    """The notes and failures earlier agents left, oldest first, for the next agent's prompt."""
    return conn.execute(
        "SELECT agent, kind, text FROM events WHERE task_id = ? AND text != '' "
        "AND kind IN (?, ?, ?, ?) ORDER BY id", (task_id, NOTE, FAILED, LIMITED, RELEASED)).fetchall()
