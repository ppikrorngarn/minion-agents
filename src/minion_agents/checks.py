"""Which --until commands may run: one file for each, in the `checks` folder next to the board.

The board file is the agents' to write, also for one held by examples/confine.sh, so a command found there
proves nothing. The dispatcher runs it outside every limit, so `add` also leaves a file here, in a folder
no confined agent may write, and the dispatcher runs only a command that has one. The file's name is a digest
of the task, the command and the folder it runs in, so none of the three can be changed on the board.
"""
import hashlib
import json

from . import paths

FOLDER = "checks"


def _name(task_id, cmd, cwd):
    return hashlib.sha256(json.dumps([task_id, cmd, cwd]).encode()).hexdigest() + ".json"


def allow(board, task_id, cmd, cwd):
    """Let the dispatcher run this check. Raises OSError where this program may not write."""
    text = json.dumps({"task": task_id, "command": cmd, "folder": cwd}, indent=2) + "\n"
    paths.write_under(board, (FOLDER, _name(task_id, cmd, cwd)), text)


def allowed(board, task_id, cmd, cwd):
    return (board / FOLDER / _name(task_id, cmd, cwd)).is_file()


def forget(board, task_id, cmd, cwd):
    """Remove the file of a deleted task's check. One that stays behind is harmless: no task has its ID."""
    try:
        (board / FOLDER / _name(task_id, cmd, cwd)).unlink()
    except OSError:
        pass
