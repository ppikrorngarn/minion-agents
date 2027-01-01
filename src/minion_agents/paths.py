"""Where minion-agents keeps its files, and how to point it somewhere else.

Three files: the board (board.db), the agent settings (agents.json) and the
dispatcher log (dispatch.log). Each is found the first way that applies:

1. its own variable: MINION_AGENTS_DB, MINION_AGENTS_AGENTS, MINION_AGENTS_LOG
2. MINION_AGENTS_HOME, one folder that holds all three (also `minion-agents --home DIR`)
3. the usual place for the platform:

    macOS    ~/Library/Application Support/minion-agents  (log in ~/Library/Logs/minion-agents)
    Linux    $XDG_CONFIG_HOME/minion-agents (agents.json), $XDG_DATA_HOME/minion-agents (board.db),
             $XDG_STATE_HOME/minion-agents (dispatch.log); defaults ~/.config, ~/.local/share, ~/.local/state
    Windows  %APPDATA%\\minion-agents (agents.json), %LOCALAPPDATA%\\minion-agents (board.db, dispatch.log)

Use MINION_AGENTS_HOME to develop or try things out without touching the real board.
"""
import contextlib
import os
import shutil
import sqlite3
import sys
from pathlib import Path

APP = "minion-agents"
FORMER_APP = "nextrunner"  # the name up to 0.3.0; its folders move over once, see adopt_former_dirs


def _env_dir(name):
    value = os.environ.get(name)
    return Path(value).expanduser() if value else None


def _platform_dirs(app=APP):
    """(config, data, log) folders for this platform."""
    home = Path.home()
    if sys.platform == "darwin":
        support = home / "Library" / "Application Support" / app
        return support, support, home / "Library" / "Logs" / app
    if sys.platform == "win32":
        config = _env_dir("APPDATA") or home / "AppData" / "Roaming"
        local = _env_dir("LOCALAPPDATA") or home / "AppData" / "Local"
        return config / app, local / app, local / app
    return ((_env_dir("XDG_CONFIG_HOME") or home / ".config") / app,
            (_env_dir("XDG_DATA_HOME") or home / ".local" / "share") / app,
            (_env_dir("XDG_STATE_HOME") or home / ".local" / "state") / app)


def former_variables():
    """The variables of the former name that are still set; they no longer do anything, so they must be renamed."""
    prefix = FORMER_APP.upper() + "_"
    return sorted(v for v in os.environ if v.startswith(prefix))


def _in_use(board):
    """True while another process has the board open. SQLite keeps the -shm file while any connection is open
    and removes it when the last one closes, so a leftover from a crash goes away once we open and close it here."""
    shm = board.with_name(board.name + "-shm")
    if not shm.exists():
        return False
    try:
        conn = sqlite3.connect(board, timeout=1)
        try:
            conn.execute("SELECT count(*) FROM sqlite_master").fetchone()  # connect() alone never opens the file
        finally:
            conn.close()
    except sqlite3.Error:
        return True
    return shm.exists()


def adopt_former_dirs():
    """Move the folders the tool used under its former name to the new name, once.

    Returns (moved, problems): [(old, new)] that moved, and one line for each folder left where it was.
    Only the platform defaults move, and only when the new folder does not exist yet, so nothing is ever
    overwritten. Nothing moves while a variable points the files elsewhere, or while the former command is
    still installed: its dispatcher could still be writing there, and would start an empty board after the move.
    """
    if is_sandboxed() or former_variables():
        return [], []
    pairs = [(old, new) for old, new in dict(zip(_platform_dirs(FORMER_APP), _platform_dirs(), strict=True)).items()
             if old.is_dir() and not new.exists()]
    if not pairs:
        return [], []
    if shutil.which(FORMER_APP):
        return [], [f"{old} stays where it is while `{FORMER_APP}` is installed: stop its dispatcher, "
                    f"run `uv tool uninstall {FORMER_APP}`, then run any command again" for old, _ in pairs]
    moved, problems = [], []
    for old, new in pairs:
        if _in_use(old / "board.db"):
            problems.append(f"{old} is still in use: stop the dispatcher that uses it, then run any command again")
            continue
        try:
            new.parent.mkdir(parents=True, exist_ok=True)
            old.rename(new)
        except OSError as err:
            if not old.exists() and new.exists():  # another command moved it a moment ago
                continue
            problems.append(f"could not move {old} to {new} ({err}); stop anything using it and run again")
        else:
            moved.append((old, new))
    return moved, problems


def _pick(var, filename, which):
    explicit = os.environ.get(var)
    if explicit:
        return Path(explicit).expanduser()
    root = _env_dir("MINION_AGENTS_HOME")
    return root / filename if root else _platform_dirs()[which] / filename


def agents_file():
    return _pick("MINION_AGENTS_AGENTS", "agents.json", 0)


def db_file():
    return _pick("MINION_AGENTS_DB", "board.db", 1)


def log_file():
    """The dispatcher log. With only MINION_AGENTS_DB set, it sits next to that board so a trial run stays in one folder."""
    explicit, db = os.environ.get("MINION_AGENTS_LOG"), os.environ.get("MINION_AGENTS_DB")
    if not explicit and db and not os.environ.get("MINION_AGENTS_HOME"):
        return Path(db).expanduser().parent / "dispatch.log"
    return _pick("MINION_AGENTS_LOG", "dispatch.log", 2)


def describe():
    """[(label, path, why)] for `minion-agents where`: each file and the setting that put it there."""
    def why(var):
        if os.environ.get(var):
            return var
        return "MINION_AGENTS_HOME" if os.environ.get("MINION_AGENTS_HOME") else "platform default"
    return [("board", db_file(), why("MINION_AGENTS_DB")),
            ("agents", agents_file(), why("MINION_AGENTS_AGENTS")),
            ("log", log_file(), why("MINION_AGENTS_LOG"))]


def private_dir(path):
    """Make the folder if needed. A folder made here is readable by this user only; an existing one keeps its mode."""
    path = Path(path)
    if not path.exists():
        path.mkdir(parents=True, exist_ok=True)
        os.chmod(path, 0o700)
    return path


def private_file(path, text=None):
    """Write `text` to `path` (or just create it), readable by this user only, whether or not it existed."""
    path = Path(path)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | (os.O_TRUNC if text is not None else 0), 0o600)
    with os.fdopen(fd, "w") as f:
        if text is not None:
            f.write(text)
    os.chmod(path, 0o600)
    return path


def is_plain_name(name):
    """Whether `name` is one file or folder name, not a path that leads somewhere else."""
    return bool(name) and name not in (".", "..") and not any(c in name for c in ("/", os.sep, "\0"))


def write_under(base, names, text):
    """Write `text` to base/names..., readable by this user only, for folders below `base` that an agent may write too.

    A link found on the way is refused, and one in place of the file is replaced, never followed: this program
    writes with the person's rights, so following it would change a file of the agent's choosing.
    """
    if not all(is_plain_name(name) for name in names):
        raise OSError(f"not plain names: {names!r}")
    path = Path(base).joinpath(*names)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if os.name == "nt":  # no dir_fd there
        folder = Path(base)
        for name in names[:-1]:
            folder = folder / name
            if folder.is_symlink():
                raise OSError(f"{folder} is a link")
            private_dir(folder)
        path.unlink(missing_ok=True)
        out = os.open(path, flags, 0o600)
    else:
        # Each step starts from the folder already open, so nothing can be swapped in behind the check.
        at = os.open(base, os.O_RDONLY | os.O_DIRECTORY)
        try:
            for name in names[:-1]:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(name, 0o700, dir_fd=at)
                below = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=at)
                os.close(at)
                at = below
            with contextlib.suppress(FileNotFoundError):
                os.unlink(names[-1], dir_fd=at)
            out = os.open(names[-1], flags | os.O_NOFOLLOW, 0o600, dir_fd=at)
        finally:
            os.close(at)
    with os.fdopen(out, "w", errors="backslashreplace") as f:
        f.write(text)
    return path


def inside(path, root):
    """True when `path` is `root` or lies under it, after expanding ~ and following links."""
    try:
        Path(path).expanduser().resolve().relative_to(Path(root).expanduser().resolve())
    except ValueError:
        return False
    return True


VARIABLES = ("MINION_AGENTS_HOME", "MINION_AGENTS_DB", "MINION_AGENTS_AGENTS", "MINION_AGENTS_LOG")


def _platform_variables():
    """The variables that move the platform's own folders, see _platform_dirs."""
    return {"darwin": (), "win32": ("APPDATA", "LOCALAPPDATA")}.get(
        sys.platform, ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME"))


def is_sandboxed():
    """True when any of the variables above moved a file away from the platform default."""
    return any(os.environ.get(v) for v in VARIABLES)


def make_absolute():
    """Rewrite each variable that says where the files are as a full path, when it is set.

    Every program this one starts inherits them: an agent, a check, a hook, the UI's dispatcher. An agent
    starts in its task's folder, where a relative path would name another board, made empty on first use.
    A ".." stays as it is: after a link, dropping it would name another folder.
    """
    for var in VARIABLES + _platform_variables():
        if os.environ.get(var):
            path = Path(os.environ[var]).expanduser()
            # A full path needs no current folder, which may be gone: an agent can remove the folder it works in.
            os.environ[var] = str(path if path.is_absolute() else Path.cwd() / path)
