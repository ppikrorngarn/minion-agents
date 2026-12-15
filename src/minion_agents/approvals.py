"""Which tasks may change something: a file for each, in the `approvals` folder next to the board.

The board file is the agents' to write, so a task there without a hold proves nothing: an agent can clear the
hold, write a task of its own, or change the text after a person read it. An edit or commit task therefore runs
only with a file here, in a folder no agent held by examples/confine.sh may write. The file's name holds a digest
of everything the run acts on, so an approval covers that text, agent, folder and level and nothing else.

A file is <task>.<digest>.<state>:
  held   added with --hold: `ok` approves this text only, and nobody may take the task before
  ok     may run
  run    someone has the task; the file's time is when that claim runs out, after which it may be taken again
A task that is done, cancelled or blocked has none, so it cannot be set back to ready on the board and run again.
"""
import contextlib
import hashlib
import json
import os
import secrets
import time

from . import paths

FOLDER = "approvals"
FIELDS = ("id", "title", "body", "cwd", "assignee", "strict", "edit", "commit_changes", "follows", "model")


def needed(task):
    """Whether this task may change something, so that it needs an approval. A read task never does."""
    return bool(task["edit"] or task["commit_changes"])


def _name(task, state):
    digest = hashlib.sha256(json.dumps([task[f] for f in FIELDS]).encode()).hexdigest()
    return f"{task['id']}.{digest}.{state}"


def _files(board, task_id, state=None):
    """The task's files, or only those in one state."""
    try:
        names = os.listdir(board / FOLDER)
    except FileNotFoundError:
        return []
    parts = [(name, name.rsplit(".", 2)) for name in names]
    return [board / FOLDER / name for name, p in parts if len(p) == 3 and p[0] == task_id and state in (None, p[2])]


def _write(board, task, state):
    text = json.dumps({f: task[f] for f in FIELDS}, indent=2) + "\n"
    paths.write_under(board, (FOLDER, _name(task, state)), text)


def hold(board, task):
    """Remember the text a person is to approve. Raises OSError where this program may not write."""
    _write(board, task, "held")


def grant(board, task):
    """Let this task run, with the text it has now, and drop what was there for it. Raises OSError as hold does."""
    _write(board, task, "ok")
    forget(board, task["id"], keep=_name(task, "ok"))


def changed(board, task):
    """Whether the task was added held with another text than it has now."""
    held = _files(board, task["id"], "held")
    return bool(held) and _name(task, "held") not in [f.name for f in held]


def take(board, task, until):
    """Use the approval for a claim that ends at `until`. False when there is none for this text, or it is in use."""
    if _files(board, task["id"], "held"):
        return False
    if not needed(task):
        return True
    free, used = (board / FOLDER / _name(task, state) for state in ("ok", "run"))
    try:
        try:
            os.utime(free, (until, until))  # before the rename, so a file in use never looks as if its claim ran out
            os.replace(free, used)
            return True
        except FileNotFoundError:
            pass
        mine = used.with_suffix("." + secrets.token_hex(4))  # one taker wins the rename, and looks at what it got
        if used.stat().st_mtime >= time.time():
            return False
        os.replace(used, mine)
        fresh = mine.stat().st_mtime >= time.time()
        if not fresh:
            os.utime(mine, (until, until))
        os.replace(mine, used)
        return not fresh
    except OSError:
        return False


def extend(board, task_id, until):
    for file in _files(board, task_id, "run"):
        with contextlib.suppress(OSError):
            os.utime(file, (until, until))


def give_back(board, task_id):
    """The claim ended without a result: the same text may be tried again."""
    for file in _files(board, task_id, "run"):
        with contextlib.suppress(OSError):
            os.replace(file, file.with_suffix(".ok"))


def forget(board, task_id, keep=None):
    for file in _files(board, task_id):
        if file.name != keep:
            with contextlib.suppress(OSError):
                file.unlink()
