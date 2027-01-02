"""The board file: schema, connection, and the few helpers everything shares."""
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from . import paths

TASKS_TABLE = """
CREATE TABLE IF NOT EXISTS tasks (
    id            TEXT PRIMARY KEY,
    title         TEXT NOT NULL,
    body          TEXT NOT NULL DEFAULT '',
    cwd           TEXT,
    assignee      TEXT,
    strict        INTEGER NOT NULL DEFAULT 0,
    edit          INTEGER NOT NULL DEFAULT 0,
    commit_changes INTEGER NOT NULL DEFAULT 0,
    follows       TEXT,
    held          INTEGER NOT NULL DEFAULT 0,
    fanout        TEXT,
    model         TEXT,
    status        TEXT NOT NULL DEFAULT 'ready'
                  CHECK (status IN ('ready', 'running', 'done', 'blocked', 'cancelled')),
    claimed_by    TEXT,
    claim_expires REAL,
    claim_token   TEXT,
    attempts      INTEGER NOT NULL DEFAULT 0,
    result        TEXT,
    created_by    TEXT NOT NULL,
    created_at    REAL NOT NULL,
    updated_at    REAL NOT NULL
);
"""

# One row per `--after`: the task waits until the task it names is done. A table of its own, because a task may
# wait on several. Rows go when either task is deleted (delete refuses to leave a waiting task without its target).
DEPS_TABLE = """
CREATE TABLE IF NOT EXISTS task_deps (
    task_id  TEXT NOT NULL,
    after_id TEXT NOT NULL,
    PRIMARY KEY (task_id, after_id)
);
CREATE INDEX IF NOT EXISTS task_deps_after ON task_deps(after_id);
"""

# One row per `--until`: a shell command a person gave, run by the dispatcher. passed_at is set once it exits 0
# (or when `ok` releases it by hand) and the check never runs again; the last_* columns say how the latest try went.
# lease_until is set while a dispatcher runs the check, so another one on the same board leaves it alone.
CHECKS_TABLE = """
CREATE TABLE IF NOT EXISTS task_checks (
    task_id     TEXT NOT NULL,
    cmd         TEXT NOT NULL,
    passed_at   REAL,
    last_exit   INTEGER,
    last_line   TEXT NOT NULL DEFAULT '',
    last_run_at REAL,
    lease_until REAL,
    PRIMARY KEY (task_id, cmd)
);
"""

# One row per running `dispatch --loop`: the agents it can start, as JSON, and how long that may be believed.
# Loops may each have an agents.json of their own, and a task is blocked only when none of them can take it.
LOOPS_TABLE = """
CREATE TABLE IF NOT EXISTS loops (
    id     TEXT PRIMARY KEY,
    agents TEXT NOT NULL,
    until  REAL NOT NULL
);
"""

EVENTS_INDEX = "CREATE INDEX IF NOT EXISTS events_task ON events(task_id, at)"  # board_view asks for the last event of every task

# The REFERENCES on events.task_id is documentation only: PRAGMA foreign_keys
# is left off (SQLite's default), which is also what lets widen_status drop
# and rebuild tasks while the events rows keep pointing at it by name.
SCHEMA = TASKS_TABLE + DEPS_TABLE + CHECKS_TABLE + LOOPS_TABLE + """
CREATE TABLE IF NOT EXISTS events (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    at      REAL NOT NULL,
    agent   TEXT NOT NULL,
    kind    TEXT NOT NULL,
    text    TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS agents (
    name       TEXT PRIMARY KEY,
    down_until REAL NOT NULL,
    reason     TEXT NOT NULL DEFAULT ''
);
""" + EVENTS_INDEX + ";"


def open_deps_sql(table="tasks"):
    """SQL that is true while a task of `table` names a task that is not done yet."""
    return (f"EXISTS (SELECT 1 FROM task_deps d JOIN tasks a ON a.id = d.after_id "
            f"WHERE d.task_id = {table}.id AND a.status != 'done')")


def open_checks_sql(table="tasks"):
    """SQL that is true while a task of `table` has an --until check that has not passed."""
    return f"EXISTS (SELECT 1 FROM task_checks c WHERE c.task_id = {table}.id AND c.passed_at IS NULL)"


def waiting_sql(table="tasks"):
    """SQL that is true while a task of `table` waits on another task or on a check."""
    return f"({open_deps_sql(table)} OR {open_checks_sql(table)})"


# A task is free when it is ready, or when its claim ran out (the agent died), and nobody is holding it
# back for approval. It is claimable when, besides, every task and check it waits on is done.
FREE = "held = 0 AND (status = 'ready' OR (status = 'running' AND claim_expires < :now))"
CLAIMABLE = f"{FREE} AND NOT {waiting_sql()}"

# Event kinds, named once: every write to the events table and every read of it uses these.
CREATED = "created"
CLAIMED = "claimed"
NOTE = "note"
BEAT = "beat"
DONE = "done"
RELEASED = "released"
FAILED = "failed"
FAILED_BEFORE_REOPEN = "failed-before-reopen"  # a failure reopen forgot, kept so the history stays readable
LIMITED = "limited"
BLOCKED = "blocked"
SESSION = "session"
RUN = "run"
COMMIT = "commit"
HOOK = "hook"
APPROVED = "approved"
HELD = "held"  # the board had it free, but no approval covers it
CANCELLED = "cancelled"
REOPENED = "reopened"
FAN_OUT = "fan-out"


def now():
    return time.time()


class Board(sqlite3.Connection):
    """A connection that knows the folder the board was opened in. SQLite follows a link in place of board.db,
    and an agent may write that file, so asking SQLite could name a folder of the agent's choosing."""
    folder = None


def connect(path=None):
    """Open the board, making it if needed. The board file is readable by this user only; so is a folder made here."""
    path = Path(path) if path else paths.db_file()
    paths.private_dir(path.parent)
    paths.private_file(path)  # SQLite gives the WAL and lock files the same mode as the board
    conn = sqlite3.connect(path, timeout=5, isolation_level=None, factory=Board)
    conn.folder = Path(os.path.abspath(path)).parent
    conn.row_factory = sqlite3.Row
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'tasks'").fetchone():
            create(conn)
        # Also after create: an older version may have begun the same board just before, and create leaves that one alone.
        migrate(conn, path)
        complete(conn)
        conn.execute(EVENTS_INDEX)  # also on boards made before the index; IF NOT EXISTS makes it a no-op once built
        conn.execute("PRAGMA synchronous = NORMAL")
    except BaseException:
        conn.close()  # a failed open must not keep the file: Windows cannot move or delete an open board
        raise
    return conn


def create(conn, patience=5):
    """Make the tables of a new board, all of them or none, also when several programs open it at the same moment.

    The tables and the version are written in one transaction. The openers take turns for it, and the one that
    waited finds the board made. Done one statement at a time, another opener could find the tasks table
    without the rest, take the board for an old one and fail. SQLite does not wait for a lock when it
    switches to WAL, so that is tried again for `patience` seconds, as long as any other lock is waited for.
    """
    give_up = time.monotonic() + patience
    while True:
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            break
        except sqlite3.OperationalError as err:
            if "locked" not in str(err) or time.monotonic() > give_up:
                raise
            time.sleep(0.05)
    with tx(conn):
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'tasks'").fetchone():
            make_tables(conn)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def make_tables(conn):
    """Make each table of the schema that is not there yet."""
    for statement in SCHEMA.split(";"):
        if statement.strip():
            conn.execute(statement)


def complete(conn):
    """Add the tables an older version never got to, when it was stopped while it made the board.

    It made them one at a time, tasks first. No migration adds events or agents, which every board has had.
    """
    found = conn.execute("SELECT count(*) FROM sqlite_master WHERE type = 'table' AND name IN ('events', 'agents')")
    if found.fetchone()[0] < 2:
        with tx(conn):
            make_tables(conn)


def migrate(conn, path):
    """Bring an old board up to the current schema, one numbered step at a time.

    Steps already done are skipped, not stopped at: a board stamped partway
    through the list still gets every later step, even ones added after it
    was last opened.

    Each step runs inside its own BEGIN IMMEDIATE and reads the version again
    once it holds the write lock, so two processes opening an old board at
    once take turns: the one that waited sees the step is done and skips it.
    """
    for version, step in enumerate(MIGRATIONS, start=1):
        if conn.execute("PRAGMA user_version").fetchone()[0] >= version:
            continue
        with tx(conn):
            if conn.execute("PRAGMA user_version").fetchone()[0] < version:
                step(conn, path)
                conn.execute(f"PRAGMA user_version = {version}")


def widen_status(conn, path):
    """Rebuild the tasks table so status may be 'cancelled'. SQLite cannot change a CHECK in place.

    Runs inside the migration's transaction. A copy of the board is kept next
    to it first, made through SQLite itself so rows that are still only in
    the WAL file are included. Rows, columns, IDs and the events table are
    untouched; events keep pointing at `tasks` by name.
    """
    if "'cancelled'" in conn.execute("SELECT sql FROM sqlite_master WHERE name = 'tasks'").fetchone()["sql"]:
        return
    backup = path.with_name(path.name + ".before-cancel")
    if not backup.exists():
        # A separate reader copies the committed board, WAL contents included:
        # conn itself is inside the migration's write transaction, and a copy
        # of the file alone could miss rows that are still only in the WAL.
        # The copy lands on a private temporary name first and is renamed into
        # place only when complete, so a failed try leaves no half-made backup
        # that the next open would mistake for a finished one.
        tmp = backup.with_name(backup.name + ".tmp")
        tmp.unlink(missing_ok=True)  # a leftover from an earlier failed try
        paths.private_file(tmp)
        src = sqlite3.connect(path)
        dest = sqlite3.connect(tmp)
        try:
            try:
                src.backup(dest)
            finally:
                dest.close()
                src.close()
            os.replace(tmp, backup)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    cols = ", ".join(col["name"] for col in conn.execute("PRAGMA table_info(tasks)"))
    conn.execute(TASKS_TABLE.replace("IF NOT EXISTS tasks", "tasks_new"))
    conn.execute(f"INSERT INTO tasks_new ({cols}) SELECT {cols} FROM tasks")
    conn.execute("DROP TABLE tasks")
    conn.execute("ALTER TABLE tasks_new RENAME TO tasks")


def _add_column(conn, name, decl, table="tasks"):
    """Add a column unless it is already there: a board made before versions were kept may already have it."""
    if name not in {col["name"] for col in conn.execute(f"PRAGMA table_info({table})")}:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")


# One step per schema change, in the order they were made. The board keeps
# how far it got in PRAGMA user_version; a board made before versions were
# kept starts at 0 even when fully built, so each step checks its own change.
MIGRATIONS = [
    lambda conn, path: _add_column(conn, "edit", "INTEGER NOT NULL DEFAULT 0"),  # board made before --edit
    lambda conn, path: _add_column(conn, "claim_token", "TEXT"),  # board made before claim tokens
    lambda conn, path: _add_column(conn, "commit_changes", "INTEGER NOT NULL DEFAULT 0"),  # before --commit
    lambda conn, path: _add_column(conn, "follows", "TEXT"),  # board made before --follow
    lambda conn, path: _add_column(conn, "held", "INTEGER NOT NULL DEFAULT 0"),  # board made before --hold
    lambda conn, path: _add_column(conn, "fanout", "TEXT"),  # board made before fan-out
    widen_status,  # board made before `cancel`: the CHECK on status must be rebuilt
    lambda conn, path: _add_column(conn, "model", "TEXT"),  # board made before --model
    lambda conn, path: [conn.execute(stmt) for stmt in DEPS_TABLE.split(";") if stmt.strip()],  # before --after
    lambda conn, path: [conn.execute(stmt) for stmt in CHECKS_TABLE.split(";") if stmt.strip()],  # before --until
    lambda conn, path: _add_column(conn, "lease_until", "REAL", "task_checks"),  # before dispatchers shared the checks
    lambda conn, path: conn.execute(LOOPS_TABLE),  # before loops told each other which agents they start
]
SCHEMA_VERSION = len(MIGRATIONS)


@contextmanager
def tx(conn):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def log(conn, task_id, agent, kind, text=""):
    """Add one event to a task. Returns False, writing nothing, when the task is gone (deleted meanwhile).

    The check is in the same statement as the insert, so no event can outlive its task.
    """
    return conn.execute(
        "INSERT INTO events (task_id, at, agent, kind, text) SELECT ?, ?, ?, ?, ? "
        "WHERE EXISTS (SELECT 1 FROM tasks WHERE id = ?)",
        (task_id, now(), agent, kind, text, task_id),
    ).rowcount == 1


def board_dir(conn):
    """The folder holding the board file."""
    if getattr(conn, "folder", None):
        return conn.folder
    return Path(conn.execute("PRAGMA database_list").fetchone()["file"]).parent


def get(conn, task_id):
    return conn.execute(f"SELECT *, {waiting_sql()} AS waiting FROM tasks WHERE id = ?", (task_id,)).fetchone()
