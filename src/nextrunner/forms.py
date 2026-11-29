"""Turning what someone typed into a new task. Used by the full-screen UI."""
import os

from . import paths
from .config import load_config
from .board import ME, add, check_new_task


def add_from_answers(conn, answers, follows=None):
    """Turn the UI's add form into a task. Returns (task id or None, message)."""
    title = answers.get("title", "").strip()
    if not title:
        return None, "cancelled: no title"
    level = (answers.get("level") or "r").strip().lower()[:1]
    if level not in "rec":
        return None, f"cancelled: level must be r, e or c, not {level!r}"
    to = answers.get("to", "").strip() or None
    strict = answers.get("strict", "").strip().lower().startswith("y")
    cwd = answers.get("cwd", "").strip() or None
    try:
        roots = load_config().roots if paths.agents_file().exists() else []  # no file yet: any folder goes
        cwd = check_new_task(conn, to, strict, cwd, level in "ec", level == "c", follows, roots)
    except ValueError as err:  # also ConfigError: a bad agents.json cancels the form, not the UI
        return None, f"cancelled: {err}"
    if cwd and not os.path.isdir(cwd):
        return None, f"cancelled: no folder {cwd}"
    hold = answers.get("hold", "").strip().lower().startswith("y")
    task_id = add(conn, title, answers.get("body", "").strip(), to, strict, cwd, ME,
                  edit=level in "ec", commit=level == "c", follows=follows, hold=hold)
    return task_id, f"added {task_id}"
