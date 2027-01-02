"""Several `dispatch --loop` on one board, each with its own agents: what they say about themselves, and who takes what."""
import contextlib
import json
import sqlite3
import threading

from .agents import outside_roots
from .board import failed_agents, meant_for
from .db import board_dir, now, tx
from .limits import MAX_ATTEMPTS
from .routing import command_for, is_up

GRACE = 120  # seconds a loop is believed after it last said what it starts, and that a new loop waits before it blocks a task
SAY_EVERY = 30  # seconds between two times a loop says so


class Loop:
    """One `dispatch --loop`. Used as a context manager, it keeps saying on the board which agents it starts.

    It says so on a thread and a connection of its own, since a pass may take hours. What it says holds for
    GRACE seconds, so a loop that was killed is soon not counted on, and one that restarts is not missed.
    """

    def __init__(self, conn, name):
        self.file = conn.execute("PRAGMA database_list").fetchone()["file"]
        self.name, self.agents = name, None
        self.since = self.seen = now()
        self.over = threading.Event()
        self.thread = threading.Thread(target=self.keep_saying, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.over.set()
        self.thread.join()

    def keep_saying(self):
        while not self.over.wait(SAY_EVERY):
            with contextlib.suppress(sqlite3.Error):  # no open file to be had: said again in a moment
                with contextlib.closing(sqlite3.connect(self.file, timeout=5, isolation_level=None)) as conn:
                    self.write(conn)

    def say(self, conn, agents, roots):
        """Say which agents this loop starts from now on."""
        text = json.dumps({name: {"cmd_edit": bool(spec.get("cmd_edit")), "needs_cwd": bool(spec.get("needs_cwd")),
                                  "roots": [str(root) for root in roots]} for name, spec in agents.items()})
        if text != self.agents:
            self.agents = text
            self.write(conn)

    def write(self, conn):
        self.settled()
        if self.agents is None:
            return
        with contextlib.suppress(sqlite3.OperationalError):  # locked for over 5 s: said again in a moment
            with tx(conn):
                conn.execute(f"DELETE FROM loops WHERE id = ? OR NOT ({VALID})", (self.name, now(), now() + 2 * GRACE))
                conn.execute("INSERT INTO loops (id, agents, until) VALUES (?, ?, ?)", (self.name, self.agents, now() + GRACE))

    def settled(self):
        """Whether the other loops have had time to say what they start: not right after this one started, or after the
        computer slept or its clock was set back."""
        t = now()
        if not 0 <= t - self.seen <= GRACE:
            self.since = t
        self.seen = t
        return t - self.since >= GRACE


# A row an agent wrote may hold anything: text compares as later than every number.
VALID = "typeof(until) IN ('real', 'integer') AND until BETWEEN ? AND ?"


def announced(conn, loop=None):
    """[(agent, spec)] of what the running loops other than `loop` can start. Two loops may have an agent of one name."""
    found = []
    for row in conn.execute(f"SELECT CAST(agents AS BLOB) AS agents FROM loops WHERE id != ? AND {VALID}",
                            (loop.name if loop else "", now(), now() + 2 * GRACE)):
        try:
            found += [(name, {"cmd": True, "cmd_edit": bool(spec["cmd_edit"]), "needs_cwd": bool(spec["needs_cwd"]),
                              "roots": [str(root) for root in spec["roots"]]})
                      for name, spec in json.loads(row["agents"]).items()]
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
            continue
    return found


def may_take(conn, task, name, spec):
    """Whether an agent of another loop may still run this task, now or after a rest. The same rules as in routing."""
    if task["strict"]:
        if name != meant_for(conn, task) or task["attempts"] >= MAX_ATTEMPTS:
            return False
    elif name in failed_agents(conn, task["id"]):
        return False
    if not command_for(spec, task) or (spec["needs_cwd"] and not task["cwd"]):
        return False
    try:
        return not ((task["edit"] or task["commit_changes"])
                    and outside_roots(task["cwd"] or str(board_dir(conn)), spec["roots"]))
    except (OSError, ValueError, RuntimeError):  # no folder at all, such as the home of nobody
        return False


def left_to_its_agent(conn, task, agents, loop=None):
    """Whether a task is for an agent this dispatcher does not start, and that one may still come for it."""
    first = meant_for(conn, task)
    if not first or first in agents:
        return False
    theirs = [may_take(conn, task, name, spec) for name, spec in announced(conn, loop) if name == first]
    if not task["assignee"]:  # a follow-up, for anyone if that agent is gone
        return any(theirs)
    if task["strict"]:
        return True
    if first in failed_agents(conn, task["id"]) or (theirs and not any(theirs)):
        return False
    return is_up(conn, first)


def may_come(conn, task, agents, loop=None):
    """Whether somebody else may still take a task that none of `agents` may: then it is not blocked."""
    if loop and not loop.settled():
        return True
    others = announced(conn, loop)
    if any(may_take(conn, task, name, spec) for name, spec in others):
        return True
    first = task["assignee"]  # its dispatcher may be one that says nothing here
    return bool(first) and first not in agents and first not in failed_agents(conn, task["id"]) \
        and first not in [name for name, _ in others]
