"""The dispatcher: one pass over the board, starting an agent for every free task."""
import contextlib
import os
import sqlite3
import sys
import threading
import time
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

from . import approvals, checks
from .agents import outside_roots, uses_model
from .board import attempt_number, called_off, claim, done, last_claim, last_session, release, remove_run_logs
from .config import load_config
from .db import BLOCKED, CLAIMABLE, COMMIT, DONE, FAILED, FREE, HOOK, LIMITED, RUN, SESSION, board_dir, get, log, now, \
    open_deps_sql, tx
from .limits import COOLDOWN_MIN, LIMIT_HIT, TRANSIENT, TRANSIENT_HITS, TRANSIENT_MIN, classify, limit_reason
from .loops import left_to_its_agent, may_come
from .paths import is_plain_name
from .routing import pick_agent, rest_ends, set_down
from .runner import build_prompt, command_and_session, commit_changes, git_snapshot, reset_stop, run_agent, run_check, \
    run_hook, stop_all, stop_run, CHECK_TIMEOUT

# Set in the environment of every agent the dispatcher starts, to the ID of the task it is
# running. The command line reads it: inside a run, the commands that are a person's call
# (ok, reopen, cancel, delete, down, up, init, agent) are refused, and a new edit task is held for approval.
RUN_VAR = "MINION_AGENTS_RUN"

CHECK_EVERY = 30  # seconds between two tries of one --until check under `dispatch --loop`, however many loops share the board


STOP_EVERY = 2  # seconds between two looks at whether a running task was cancelled


def start_folder(task, spec, board):
    """The folder an agent starts in for this task: the task's own, else the agent's "cwd", else the board's.

    The agent's "cwd" is for read tasks only. An edit task with no folder of its own is not sent to
    the agent's usual folder, so a default can never widen what an edit task may change.
    """
    if task["cwd"]:
        return task["cwd"]
    if spec.get("cwd") and not task["edit"]:
        return os.path.abspath(os.path.expanduser(spec["cwd"]))
    return str(board)


def self_command():
    """The command that starts this program again: the bundled app itself, or python -m minion_agents."""
    return [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, "-m", "minion_agents"]


def say_now(text):
    """Print and flush, so a log file shows each line as it happens."""
    print(text, flush=True)


def clock(t):
    """A board time as HH:MM on the local clock, for messages."""
    return time.strftime("%H:%M", time.localtime(t))


class Pass:
    """One pass over the board: the state it carries and the three moves it makes.

    `pending` are the task IDs still to schedule (oldest first; a failed task
    goes back to the front), `running` maps each submitted future to its
    (task ID, agent, token, git snapshot, event of its claim), and `flaky` counts passing errors
    per agent. start(task, agent) claims a task and submits its run,
    finish(future) records a finished run, and block(task, why) marks a task
    nobody may take blocked. Every board read and write stays on the
    dispatcher's thread and connection.
    """

    def __init__(self, conn, agents, timeout, say, hooks, pool):
        self.conn = conn
        self.agents = agents
        self.timeout = timeout
        self.say = say
        self.hooks = hooks
        self.pool = pool
        self.board = board_dir(conn)
        self.pending = []
        self.running = {}
        self.flaky = Counter()

    def fire(self, kind, task_id, agent, text):
        if kind not in self.hooks:
            return
        task = get(self.conn, task_id)
        if task is None:
            return  # deleted since the run started: nothing to tell a hook about
        problem = run_hook(self.hooks[kind], task, agent, kind, text)
        if problem:
            with tx(self.conn):
                log(self.conn, task_id, "dispatcher", HOOK, problem)
            self.say(f"{task_id} {problem}")

    def block(self, task, why):
        """Mark a task blocked, but only while it is still free.

        The UPDATE is guarded by CLAIMABLE. If someone claimed the task by
        hand since the pass looked at it, no row changes, and no blocked
        event, line or hook is written: the task belongs to its new holder.
        A board locked for over 5 s leaves it for the next pass.
        """
        try:
            self._block(task, why)
        except sqlite3.OperationalError as err:
            self.say(f"{task['id']} could not be marked blocked ({err}); left for the next pass")

    def _block(self, task, why):
        text = why.partition(": ")[2]
        with tx(self.conn):
            changed = self.conn.execute(
                f"UPDATE tasks SET status = 'blocked', claimed_by = NULL, updated_at = :now "
                f"WHERE id = :id AND {CLAIMABLE}", {"now": now(), "id": task["id"]}).rowcount == 1
            if not changed:
                return
            approvals.forget(self.board, task["id"])  # `reopen` gives it again
            log(self.conn, task["id"], "dispatcher", BLOCKED, text)
        self.say(f"{task['id']} {why}")
        self.fire(BLOCKED, task["id"], task["assignee"] or "", text)

    def start(self, task, agent):
        """Claim a task for `agent` and submit its run. True when a run started, False when the claim was lost."""
        conn, task_id = self.conn, task["id"]
        spec = self.agents[agent]
        cwd = start_folder(task, spec, self.board)
        limit = spec.get("timeout") or self.timeout  # null in agents.json is the same as leaving it out
        try:
            token = claim(conn, task_id, agent, ttl=limit + 60, steal=True, task=task)
        except sqlite3.OperationalError as err:  # locked for over 5 s: the runs already going must not die for it
            self.say(f"{task_id} could not be claimed ({err}); left for the next pass")
            return False
        if not token:  # someone else took it first, or nobody approved it
            fresh = get(conn, task_id)
            if fresh is not None and fresh["held"]:
                self.say(f"{task_id} held: nobody approved it as it is now; read it, then `minion-agents ok {task_id}`")
            return False
        since = last_claim(conn, task_id)
        self.say(f"{task_id} -> {agent}")
        before = git_snapshot(cwd) if task["commit_changes"] else None
        cmd, session = command_and_session(conn, task, agent, spec)
        if session:
            self.say(f"{task_id} resumes {agent} session {session}")
        attempt = attempt_number(conn, task_id)
        trace = self.board / "runs" / task_id / f"{attempt}-{agent}.log"
        if called_off(conn, task_id, since):  # git may have taken its time
            self.say(f"{task_id} was cancelled or deleted before {agent} started")
            return False
        future = self.pool.submit(run_agent, cmd, spec.get("reply", "stdout"),
                                  build_prompt(conn, task, agent, cwd, resuming=bool(session)), cwd, self.board,
                                  limit, session, spec.get("session"), trace, spec.get("usage"),
                                  {**os.environ, RUN_VAR: task_id},
                                  (task["model"] or spec.get("model")) if uses_model(spec) else None, token)
        self.running[future] = (task_id, agent, token, before, since)
        return True

    def stop_cancelled(self, over):
        """Until `over` is set, stop each run whose task was cancelled or deleted. Its future ends soon after,
        and finish drops it.

        This runs on a thread and a connection of its own: the dispatcher's may be busy for a minute with a
        check, a hook or a commit, while the agent goes on changing files.
        """
        file = self.conn.execute("PRAGMA database_list").fetchone()["file"]

        def watch():
            while not over.wait(STOP_EVERY):
                with contextlib.suppress(sqlite3.Error):  # locked, or no open file to be had: look again in a moment
                    with contextlib.closing(sqlite3.connect(file, timeout=5)) as conn:
                        for task_id, _, token, _, since in list(self.running.values()):
                            if called_off(conn, task_id, since):
                                stop_run(token)
        thread = threading.Thread(target=watch, daemon=True)
        thread.start()
        return thread

    def finish(self, future):
        """Record one finished run; return its task ID to try again, or None.

        A board write that fails (the file was locked for over 5 s) is said
        and left: that task keeps its claim until it expires and a later pass
        retries it, while the other finished runs are still recorded instead
        of being dropped along with it.
        """
        task_id, agent, token, before, since = self.running.pop(future)
        try:
            ok, text, session, line, limit = future.result()
        except Exception as err:  # a bug in the run itself counts as a failed run
            ok, text, session, line, limit = False, f"dispatcher error: {err}", None, "", ""
        try:
            with tx(self.conn):
                gone = get(self.conn, task_id) is None  # deleted while it ran, once its claim expired
                if not gone and line:  # write nothing that would outlive a deleted task
                    log(self.conn, task_id, agent, RUN, line)
                if not gone and session and session != last_session(self.conn, task_id, agent)[1]:
                    log(self.conn, task_id, agent, SESSION, session)
            if gone:
                problem = remove_run_logs(self.board, task_id)  # the run wrote its trace after the delete
                self.say(f"{task_id} was deleted while {agent} ran it; the result is dropped"
                         + (f" ({problem})" if problem else ""))
                return None
            if called_off(self.conn, task_id, since):  # not a failure: no retry, no rest, no hook
                self.say(f"{task_id} was cancelled while {agent} ran it")
                return None
            if ok:
                if done(self.conn, task_id, agent, text, token):
                    self.say(f"{task_id} done by {agent}")
                    task = get(self.conn, task_id)  # None if it was deleted the moment it was done
                    if task is not None and task["commit_changes"]:
                        outcome = commit_changes(task, agent, before, text)
                        with tx(self.conn):
                            if get(self.conn, task_id) is not None:  # deleted while git ran: no event to outlive it
                                log(self.conn, task_id, "dispatcher", COMMIT, outcome)
                        self.say(f"{task_id} commit: {outcome}")
                    self.fire(DONE, task_id, agent, text)
                else:
                    self.say(f"{task_id} result from {agent} was dropped: the claim was lost")
                return None
            kind = classify(limit)
            if kind == TRANSIENT:
                self.flaky[agent] += 1
                if self.flaky[agent] >= TRANSIENT_HITS:
                    kind = LIMIT_HIT  # busy this often is as good as out of quota: rest it properly
            if kind:
                minutes = TRANSIENT_MIN if kind == TRANSIENT else COOLDOWN_MIN
                reason = limit_reason(limit)
                if not release(self.conn, task_id, agent, text, kind=LIMITED, token=token) and called_off(self.conn, task_id, since):
                    return None  # cancelled a moment ago
                set_down(self.conn, agent, minutes, reason)
                self.say(f"{task_id} {agent} resting until {clock(now() + minutes * 60)} ({minutes} min): {reason}")
                self.fire(LIMITED, task_id, agent, reason)
            else:
                if not release(self.conn, task_id, agent, text, kind=FAILED, token=token) and called_off(self.conn, task_id, since):
                    return None
                self.say(f"{task_id} {agent} failed, rerouting")
                self.fire(FAILED, task_id, agent, text)
            return task_id
        except sqlite3.OperationalError as err:
            self.say(f"{task_id} board write failed ({err}); the task keeps its claim until it expires")
            return None


def lease_check(conn, row, timeout, every):
    """Take one check for this dispatcher. False when it is not due, or no longer wanted.

    Asked again right before each check, since the ones before it may have taken minutes: the task may be
    cancelled, held or deleted by now, or another dispatcher may have the check. A dispatcher that dies
    leaves its lease to run out.
    """
    t = now()
    with tx(conn):
        return conn.execute(
            "UPDATE task_checks SET lease_until = :lease WHERE task_id = :id AND cmd = :cmd AND passed_at IS NULL "
            "AND (lease_until IS NULL OR lease_until < :now) AND (last_run_at IS NULL OR last_run_at <= :due) "
            f"AND EXISTS (SELECT 1 FROM tasks t WHERE t.id = :id AND {FREE} AND NOT {open_deps_sql('t')})",
            {"lease": t + timeout + 30, "id": row["task_id"], "cmd": row["cmd"], "now": t, "due": t - every}).rowcount == 1


def run_pending_checks(conn, say, timeout, tried, every=0):
    """Run each pending --until check of a task that is otherwise free to run, one at a time, once per pass.

    `tried` holds the checks already run in this pass. A check that exits 0 is kept as passed for good;
    any other result only records how it went, and the task keeps waiting until a later pass. `every` is
    the least time between two tries of a check, counted over every dispatcher on the board.

    The checks of a task for an agent this dispatcher does not have run too: a person may start that agent by hand.
    A board write that fails (the file was locked for over 5 s) is said and left to a later pass.
    """
    rows = conn.execute(
        f"SELECT c.task_id, c.cmd, t.cwd FROM task_checks c JOIN tasks t ON t.id = c.task_id "
        f"WHERE c.passed_at IS NULL AND {FREE} AND NOT {open_deps_sql('t')} ORDER BY c.rowid", {"now": now()}).fetchall()
    for row in rows:
        key = (row["task_id"], row["cmd"])
        if key in tried:
            continue
        try:
            if not lease_check(conn, row, timeout, every):
                continue
            tried.add(key)
            if not checks.allowed(board_dir(conn), row["task_id"], row["cmd"], row["cwd"]):
                code, line = 126, "not run: the board has this check, but nobody gave it to `add` (see checks in the README)"
            elif row["cwd"] and not os.path.isdir(row["cwd"]):
                code, line = 127, f"no folder {row['cwd']}"  # run elsewhere, it could answer for the wrong project
            else:
                try:
                    code, line = run_check(row["cmd"], row["cwd"], timeout)
                except BaseException:  # Ctrl+C: give the check back, so the next dispatcher need not wait for the lease
                    with contextlib.suppress(sqlite3.Error):
                        conn.execute("UPDATE task_checks SET lease_until = NULL WHERE task_id = ? AND cmd = ?", key)
                    raise
            with tx(conn):
                conn.execute("UPDATE task_checks SET last_exit = ?, last_line = ?, last_run_at = ?, lease_until = NULL, "
                             "passed_at = CASE WHEN ? = 0 THEN ? ELSE passed_at END "
                             "WHERE task_id = ? AND cmd = ? AND passed_at IS NULL",
                             (code, line, now(), code, now(), row["task_id"], row["cmd"]))
        except sqlite3.OperationalError as err:
            say(f"{row['task_id']} check left for a later pass ({err}): {row['cmd']}")
            continue
        say(f"{row['task_id']} check {'passed' if code == 0 else f'failed (exit {code})'}: {row['cmd']}")


def dispatch(conn, agents=None, timeout=600, dry_run=False, say=say_now, jobs=1, sleep=time.sleep, hooks=None,
             roots=None, check_timeout=CHECK_TIMEOUT, check_every=0, loop=None):
    """One pass over the board: run every free task, rerouting when an agent fails.

    Up to `jobs` runs go at once in total, and up to each agent's "parallel"
    setting (default 1) on one agent. Only the agent runs happen in worker
    threads; every board read and write stays on this thread and this
    connection, so claims, tokens and rests work as they do with one job.

    `timeout` is the default for one run; an agent's own "timeout" in
    agents.json wins. A run that ends with a passing error (the model is at
    capacity) rests its agent TRANSIENT_MIN minutes, and a task that has no
    one else to go to waits inside the pass for that rest to end. A quota or
    login error rests the agent COOLDOWN_MIN minutes, and such a task is left
    for the next pass.

    `hooks` ({kind: command}) run after a task is done, limited, failed or
    blocked; by default they come from agents.json when `agents` does too.
    So do `roots`, the folders an edit task may point at: an edit task
    outside every root is blocked instead of run.

    `check_timeout` is the limit for one --until check, and `check_every` the
    least time between two tries of the same check by any dispatcher (0: every
    pass tries it).

    `loop` is the loops.Loop this pass belongs to, under `dispatch --loop`. It says on the board which agents
    it can start, and a task that none of its own may take is left to another loop that has one which may.
    Only when there is none is the task blocked.
    """
    if agents is None:
        cfg = load_config()  # one read of agents.json: agents, hooks and roots, checked before any run starts
        agents = cfg.agents
        hooks = cfg.hooks if hooks is None else hooks
        roots = cfg.roots if roots is None else roots
    hooks = hooks or {}
    roots = roots or []
    if loop and not dry_run:
        loop.say(conn, agents, roots)
    reset_stop()  # a new pass may start agents even if an earlier pass was stopped
    tried = set()  # the --until checks already run in this pass
    if not dry_run:  # a check is the person's own command: a dry run only says what would start
        run_pending_checks(conn, say, check_timeout, tried, check_every)
    free = conn.execute(f"SELECT id FROM tasks WHERE {CLAIMABLE} ORDER BY created_at, rowid", {"now": now()}).fetchall()
    over, watcher = threading.Event(), None
    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        try:
            p = Pass(conn, agents, timeout, say, hooks, pool)
            p.pending = [row["id"] for row in free]  # oldest first; a failed task goes back to the front
            listed = set(p.pending)
            while p.pending or p.running:
                busy = Counter(agent for _, agent, *_ in p.running.values())
                wake = None                    # when the earliest short rest a pending task waits on ends
                for task_id in list(p.pending):
                    if len(p.running) >= max(1, jobs):
                        break
                    task = get(conn, task_id)
                    if task is None:
                        p.pending.remove(task_id)  # deleted since the pass listed it
                        say(f"{task_id} was deleted; skipped")
                        continue
                    if not is_plain_name(task_id):  # it names the folder of the run's log
                        p.pending.remove(task_id)
                        say(f"{task_id!r} is not a plain task ID; skipped")
                        continue
                    if left_to_its_agent(conn, task, agents, loop):
                        p.pending.remove(task_id)  # no starter for this name: someone pulls the task by hand
                        continue
                    agent, why = pick_agent(conn, task, agents, busy)
                    if agent and (task["edit"] or task["commit_changes"]) and outside_roots(task["cwd"] or str(p.board), roots):
                        agent, why = None, "blocked: " + outside_roots(task["cwd"] or str(p.board), roots)
                    if why and why.startswith("blocked") and may_come(conn, task, agents, loop):
                        p.pending.remove(task_id)
                        if dry_run:
                            say(f"{task_id} is left for another loop")
                        continue
                    if agent and (task["model"] or "").startswith("-"):
                        agent, why = None, f"blocked: {task['model']!r} is an option, not a model"
                    if why == "busy":
                        continue  # its agent is running another task; look again when a run ends
                    if why == "waiting":
                        back = rest_ends(conn, task, agents)
                        if back and back - now() <= TRANSIENT_MIN * 60:
                            wake = min(wake or back, back)  # a short rest: keep the task and come back to it
                            continue
                        p.pending.remove(task_id)
                        until = f" until {clock(back)}" if back else ""
                        say(f"{task_id} waiting: every agent that could take it is resting{until}; "
                            f"run dispatch again later, or use --loop")
                        continue
                    p.pending.remove(task_id)
                    if dry_run:  # says what a pass would do, and changes nothing: no block, no hook
                        say(f"{task_id} would go to {agent}" if agent else f"{task_id} would be {why}")
                        continue
                    if not agent:
                        p.block(task, why)
                        continue
                    if p.start(task, agent):
                        busy[agent] += 1
                        watcher = watcher or p.stop_cancelled(over)
                if not p.running:
                    if wake is None:
                        break  # nothing started and nothing left to wait for
                    sleep(max(0.0, wake - now()) + 0.5)  # the only pending tasks wait on a short rest
                    continue
                finished, _ = wait(p.running, return_when=FIRST_COMPLETED)
                for future in finished:
                    again = p.finish(future)
                    if again:
                        p.pending.insert(0, again)
                # A task that waited on one just finished may be free now: run it in this pass, not the next.
                run_pending_checks(conn, say, check_timeout, tried, check_every)
                for row in conn.execute(f"SELECT id FROM tasks WHERE {CLAIMABLE} AND id IN "
                                        "(SELECT task_id FROM task_deps UNION SELECT task_id FROM task_checks) "
                                        "ORDER BY created_at, rowid", {"now": now()}).fetchall():
                    if row["id"] not in listed:
                        listed.add(row["id"])
                        p.pending.append(row["id"])
        except BaseException:  # Ctrl+C or SystemExit: the agents are in their own groups, stop them too
            stop_all()
            raise
        finally:
            over.set()
            if watcher:
                watcher.join()
