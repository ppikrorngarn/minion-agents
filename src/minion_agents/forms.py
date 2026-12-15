"""Turning what someone typed into a new task. Used by the full-screen UI."""
import os

from . import paths
from .config import load_config
from .board import ME, add, check_new_task
from .db import get


def add_from_answers(conn, answers, follows=None):
    """Turn the UI's add form into a task. Returns (task id or None, message).

    `answers` comes straight from the form's widgets: strict and hold are booleans, level is "r", "e" or "c".
    """
    title = answers.get("title", "").strip()
    if not title:
        return None, "cancelled: no title"
    level = answers.get("level") or "r"
    if level not in ("r", "e", "c"):
        return None, f"cancelled: level must be r, e or c, not {level!r}"
    to = answers.get("to", "").strip() or None
    strict = bool(answers.get("strict"))
    cwd = answers.get("cwd", "").strip() or None
    try:
        cfg = load_config() if paths.agents_file().exists() else None  # no file yet: any folder goes
        roots, agents = (cfg.roots, cfg.agents) if cfg else ([], {})
        cwd = check_new_task(conn, to, strict, cwd, level in ("e", "c"), level == "c", follows, roots, agents)
    except ValueError as err:  # also ConfigError: a bad agents.json cancels the form, not the UI
        return None, f"cancelled: {err}"
    if cwd and not os.path.isdir(cwd):
        return None, f"cancelled: no folder {cwd}"
    hold = bool(answers.get("hold"))
    try:
        task_id = add(conn, title, answers.get("body", "").strip(), to, strict, cwd, ME,
                      edit=level in ("e", "c"), commit=level == "c", follows=follows, hold=hold)
    except ValueError as err:  # the task it follows was deleted since the check above
        return None, f"cancelled: {err}"
    if not hold and get(conn, task_id)["held"]:
        return task_id, f"added {task_id}, held: the approval could not be kept next to the board"
    return task_id, f"added {task_id}"
