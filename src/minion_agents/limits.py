"""Reading an agent's failure text: a limit that rests the agent, or a failure that counts against the task."""
import re

MAX_ATTEMPTS = 3   # a strict task blocks after this many failures by its one agent
COOLDOWN_MIN = 30  # how long an agent is skipped after a quota or login error
TRANSIENT_MIN = 2  # how long it is skipped after a passing error, such as "model at capacity"
TRANSIENT_HITS = 3 # passing errors in one dispatch pass before an agent is treated as out of quota
LAST_LINES = 3     # a program says why it stopped at the end: what it printed before that is its work
LAST_CHARS = 1000  # and no more than this of those lines: one line of JSON can hold all the work of a run

MAX_SECONDS = 3_000_000_000  # the longest claim, about 95 years: later than that is no date on some systems

MAX_RUN_SECONDS = 2_000_000  # the longest run, about 23 days: on macOS and Linux, Python cannot wait for a program longer than 24.8

# What classify says about a failure text; not event kinds, though a limit is recorded as one.
TRANSIENT = "transient"  # the service is busy: rest TRANSIENT_MIN and come back to it
LIMIT_HIT = "limited"    # quota or login: rest COOLDOWN_MIN and leave the task for the next pass


# Failures that mean "this agent is unavailable", not "this task is bad".
# Phrases come from real CLI output; see LimitTextTest for the samples.
LIMIT_RE = re.compile(
    r"usage limit|rate limit|quota|hit your [^.\n]{0,40}?(limit|budget)|"
    r"out of (extra usage|(usage )?credits?|tokens|funds)|credit balance|"
    r"credits? (exhausted|depleted)|insufficient (available )?credits?|"
    r"session expired|token (has )?expired|failed to authenticate|"
    r"sign in again|log in again|run /login|run `?\w+ (auth )?login\b|invalid api key|\bHTTP 401\b|"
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


# Lines that say nothing by themselves: a stack frame, or only the brackets that close a JSON text.
FILLER_RE = re.compile(r"(at .*:\d+\)?|File \".*|[\[\]{}(),; ]*)$")

CTRL_C_EXIT = 0xC000013A  # what Windows reports for a program that Ctrl+C or Ctrl+Break ended


def limit_text(stderr, stdout, returncode):
    """The part of a failed run's output that may say the agent is unavailable: the last lines of each stream.

    The rest is the agent's work, which may well talk about a quota or quote line 429 of a file. A run that a
    signal ended (a negative code, or 128 and the signal from a shell) did not stop for a limit at all.
    """
    if returncode < 0 or 128 < returncode < 160 or returncode == CTRL_C_EXIT:
        return ""
    ends = ("\n".join([line for line in stream.splitlines() if not FILLER_RE.match(line.strip())][-LAST_LINES:])[-LAST_CHARS:]
            for stream in (stderr, stdout))
    return "\n".join(end for end in ends if end)


def classify(text):
    """LIMIT_HIT (quota or login: rest COOLDOWN_MIN), TRANSIENT (busy: rest TRANSIENT_MIN), or None."""
    if not LIMIT_RE.search(text):
        return None
    return TRANSIENT if TRANSIENT_RE.search(text) and not HARD_RE.search(text) else LIMIT_HIT


def limit_reason(text, width=200):
    """The line of an agent's output that says why it is unavailable, for the board and the log."""
    for line in text.splitlines():
        if LIMIT_RE.search(line):
            return line.strip()[:width]
    return text.strip()[:width]
