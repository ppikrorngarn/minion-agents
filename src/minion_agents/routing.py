"""Who gets a task: which agents may run it, who is resting, and who is picked."""
from collections import Counter

from .board import failed_agents, meant_for
from .db import now
from .limits import MAX_ATTEMPTS

MAX_REST_MIN = 100000  # the longest pause by hand: 69 days. A time too far off cannot be shown


def set_down(conn, name, minutes, reason=""):
    conn.execute(
        "INSERT INTO agents (name, down_until, reason) VALUES (?, ?, ?) "
        "ON CONFLICT (name) DO UPDATE SET down_until = excluded.down_until, reason = excluded.reason",
        (name, now() + minutes * 60, reason),
    )


def set_up(conn, name):
    conn.execute("DELETE FROM agents WHERE name = ?", (name,))


def is_up(conn, name):
    row = conn.execute("SELECT down_until FROM agents WHERE name = ?", (name,)).fetchone()
    return not row or row["down_until"] <= now()


def agent_row(conn, name):
    """The agent's rest record on the board (down_until, reason), or None when it has never rested."""
    return conn.execute("SELECT * FROM agents WHERE name = ?", (name,)).fetchone()


# ---- dispatcher -------------------------------------------------------------

def command_for(spec, task):
    """The command this agent runs for this task, or None if it may not take it."""
    return spec.get("cmd_edit") if task["edit"] else spec["cmd"]


def candidates(conn, task, agents):
    """The agents that may still run this task, in failover order, or (None, why) when none may."""
    first = meant_for(conn, task)
    preferred = [first] if first in agents else []
    names = preferred if task["strict"] else list(dict.fromkeys(preferred + list(agents)))
    names = [n for n in names if n in agents and command_for(agents[n], task)]
    if not names:
        return None, "blocked: no agent that may take this has a command for edit tasks"
    names = [n for n in names if task["cwd"] or not agents[n].get("needs_cwd")]
    if not names:
        return None, "blocked: every agent that may take this needs a folder, and the task has none (add it again with --cwd)"
    if task["strict"]:
        names = names if task["attempts"] < MAX_ATTEMPTS else []
    else:
        failed = failed_agents(conn, task["id"])
        names = [n for n in names if n not in failed]
    return names, None


def rest_ends(conn, task, agents):
    """When the first agent that could run this task is back, or None if none of them is resting."""
    names, _ = candidates(conn, task, agents)
    if not names:
        return None
    marks = ",".join("?" * len(names))
    row = conn.execute(f"SELECT MIN(down_until) AS t FROM agents WHERE name IN ({marks}) AND down_until > ?",
                       (*names, now())).fetchone()
    return row["t"] if row and row["t"] else None


def pick_agent(conn, task, agents, busy=()):
    """Who should run this task now: (name, None), or (None, why).

    why is 'waiting' (every agent left is resting), 'busy' (the agent it should
    go to already runs as many tasks as its "parallel" setting allows, default 1)
    or 'blocked: ...'. busy counts the runs each agent has going.
    """
    busy = busy if isinstance(busy, Counter) else Counter(busy)
    names, why = candidates(conn, task, agents)
    if names is None:
        return None, why
    waiting_on_busy = False
    for name in names:
        if not is_up(conn, name):
            continue
        if busy[name] >= agents[name].get("parallel", 1):
            # Wait for the agent the task is for rather than reroute it; a task for anyone moves on.
            if name == meant_for(conn, task):
                return None, "busy"
            waiting_on_busy = True
            continue
        return name, None
    if waiting_on_busy:
        return None, "busy"
    return None, "waiting" if names else "blocked: every agent that could take this has failed it"
