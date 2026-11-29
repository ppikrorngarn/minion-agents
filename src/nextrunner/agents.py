"""Who the dispatcher can start, which of them is resting, and who gets a task."""
import re
from collections import Counter

from . import paths
from .db import now

MAX_ATTEMPTS = 3   # a strict task blocks after this many failures by its one agent
COOLDOWN_MIN = 30  # how long an agent is skipped after a quota or login error
TRANSIENT_MIN = 2  # how long it is skipped after a passing error, such as "model at capacity"
TRANSIENT_HITS = 3 # passing errors in one dispatch pass before an agent is treated as out of quota


# Failures that mean "this agent is unavailable", not "this task is bad".
# Phrases come from real CLI output; see LimitTextTest for the samples.
LIMIT_RE = re.compile(
    r"usage limit|rate limit|quota|hit your [^.\n]{0,40}?(limit|budget)|"
    r"out of (extra usage|(usage )?credits?|tokens|funds)|credit balance|"
    r"credits? (exhausted|depleted)|insufficient (available )?credits?|"
    r"session expired|token (has )?expired|failed to authenticate|"
    r"sign in again|log in again|run /login|run `?\w+ (auth )?login\b|invalid api key|"
    r"overloaded|at capacity|temporarily unavailable|\b429\b",
    re.I,
)

# The subset of LIMIT_RE that passes on its own in minutes: the service is busy, not the
# account empty or logged out. The agent rests TRANSIENT_MIN and the pass comes back to it.
TRANSIENT_RE = re.compile(
    r"at capacity|overloaded|retry shortly|try again (later|shortly|in a (few|moment))|"
    r"temporarily unavailable|\b(429|502|503|529)\b",
    re.I,
)

# Words that make a 429 or "try again" a real limit after all: nothing to do but wait for the reset.
HARD_RE = re.compile(
    r"exhausted|depleted|out of |expired|log ?in|sign in|api key|usage limit|weekly|session limit|"
    r"budget|credit|resets? ",
    re.I,
)


def classify(text):
    """'limited' (quota or login: rest COOLDOWN_MIN), 'transient' (busy: rest TRANSIENT_MIN), or None."""
    if not LIMIT_RE.search(text):
        return None
    return "transient" if TRANSIENT_RE.search(text) and not HARD_RE.search(text) else "limited"


def limit_reason(text, width=200):
    """The line of an agent's output that says why it is unavailable, for the board and the log."""
    for line in text.splitlines():
        if LIMIT_RE.search(line):
            return line.strip()[:width]
    return text.strip()[:width]


LISTS = "$lists"  # the agents.json key that holds named word lists, spliced in where a command says "@name"
HOOKS = "$hooks"  # the agents.json key that holds commands the dispatcher runs when a task ends
ROOTS = "$roots"  # the agents.json key that lists the folders edit tasks may point at
HOOK_KINDS = ("done", "limited", "failed", "blocked")
HOOK_FIELDS = {"id", "title", "agent", "kind", "text"}  # placeholders a hook command may use


def expand(raw):
    """agents.json as loaded -> {name: spec} with every "@name" command word replaced by that list's words.

    {"$lists": {"name": ["word", ...]}, "NAME": {...}}. A list may not refer to
    another list. Raises ValueError for a list that does not exist or is not a
    list of strings, so the caller can say which.
    """
    if not isinstance(raw, dict):
        raise ValueError("agents.json must be an object")
    lists = raw.get(LISTS, {})
    if not isinstance(lists, dict):
        raise ValueError(f"{LISTS} must be an object of named lists")
    for name, words in lists.items():
        if not isinstance(words, list) or not all(isinstance(w, str) for w in words):
            raise ValueError(f"{LISTS}.{name} must be a list of strings")
        for word in words:
            if word.startswith("@") and word[1:] in lists:
                raise ValueError(f"{LISTS}.{name}: a list may not use another list ({word})")
    agents = {}
    for name, spec in raw.items():
        if name.startswith("$"):
            continue  # $lists, $hooks: settings, not agents
        if isinstance(spec, dict):
            spec = dict(spec)
            for key, command in spec.items():
                if key.startswith("cmd") and isinstance(command, list):
                    spec[key] = splice(command, lists, f"{name}.{key}")
        agents[name] = spec
    return agents


def splice(command, lists, where=""):
    words = []
    for word in command:
        if isinstance(word, str) and word.startswith("@") and len(word) > 1:
            if word[1:] not in lists:
                raise ValueError(f"{where}: no list named {word[1:]!r} in {LISTS}")
            words.extend(lists[word[1:]])
        else:
            words.append(word)
    return words


def hooks_of(raw, lists=None):
    """The validated "$hooks" of agents.json as loaded: {kind: [command words]}. Raises ValueError."""
    hooks = raw.get(HOOKS, {}) if isinstance(raw, dict) else {}
    if not isinstance(hooks, dict):
        raise ValueError(f"{HOOKS} must be an object with keys among {', '.join(HOOK_KINDS)}")
    lists = raw.get(LISTS, {}) if lists is None and isinstance(raw, dict) else (lists or {})
    out = {}
    for kind, command in hooks.items():
        if kind not in HOOK_KINDS:
            raise ValueError(f"{HOOKS}.{kind}: unknown; hooks are {', '.join(HOOK_KINDS)}")
        if not isinstance(command, list) or not command or not all(isinstance(w, str) for w in command):
            raise ValueError(f"{HOOKS}.{kind} must be a non-empty list of strings")
        out[kind] = splice(command, lists if isinstance(lists, dict) else {}, f"{HOOKS}.{kind}")
    return out


def roots_of(raw):
    """The validated "$roots" of agents.json as loaded: [folder, ...]. Raises ValueError."""
    roots = raw.get(ROOTS, []) if isinstance(raw, dict) else []
    if not isinstance(roots, list) or not all(isinstance(r, str) and r for r in roots):
        raise ValueError(f"{ROOTS} must be a list of folders")
    return roots


def outside_roots(folder, roots):
    """Why `folder` may not hold an edit task under these roots, or None when it may (or no roots are set)."""
    if roots and not any(paths.inside(folder, root) for root in roots):
        return f"{folder} is outside {ROOTS} in agents.json ({', '.join(roots)})"
    return None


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
    preferred = [task["assignee"]] if task["assignee"] else []
    names = preferred if task["strict"] else list(dict.fromkeys(preferred + list(agents)))
    names = [n for n in names if command_for(agents[n], task)]
    if not names:
        return None, "blocked: no agent that may take this has a command for edit tasks"
    if task["strict"]:
        names = names if task["attempts"] < MAX_ATTEMPTS else []
    else:
        failed = {r["agent"] for r in conn.execute(
            "SELECT agent FROM events WHERE task_id = ? AND kind = 'failed'", (task["id"],))}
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
            if name == task["assignee"]:
                return None, "busy"
            waiting_on_busy = True
            continue
        return name, None
    if waiting_on_busy:
        return None, "busy"
    return None, "waiting" if names else "blocked: every agent that could take this has failed it"
