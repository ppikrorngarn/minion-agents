"""`minion-agents agent add | remove | edit | presets`: change agents.json one agent at a time.

The file stays the one place an agent's command and limits live; these commands only save
hand-editing JSON for the common cases. A preset is a ready-made entry for a real agent
program, with its most restrictive read flags and its edit flags, kept in presets.json.
"""
import json
import os
import subprocess
from importlib import resources

from . import config, paths
from .agents import LISTS
from .setup import doctor, split_command


def presets():
    """{name: {"about": text, "agent": spec, "lists": {name: words}}} as shipped."""
    return json.loads(resources.files("minion_agents").joinpath("presets.json").read_text(encoding="utf-8"))


def read_raw():
    """agents.json as written, or {} when there is none yet. Raises ValueError when it cannot be changed safely."""
    path = paths.agents_file()
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))  # JSON is UTF-8 whatever this machine's own encoding is
    except ValueError as err:  # also a file that is not UTF-8
        raise ValueError(f"{path} is not valid JSON: {err}; fix it by hand first") from err
    if not isinstance(raw, dict):
        raise ValueError(f"{path} must be an object; fix it by hand first")
    if not isinstance(raw.get(LISTS, {}), dict):
        raise ValueError(f"{LISTS} in {path} must be an object of named lists; fix it by hand first")
    return raw


def write_raw(raw, before):
    """Write agents.json, unless the change adds a problem the file did not have. `before` is the file as read.

    The whole file is written again with two-space indentation; its values and key order stay as they were.
    It is written beside the old one and then swapped in, so a write that fails halfway (a full disk)
    leaves the old file whole.
    """
    known = set(config.problems(before)) if before else set()
    new = [text for text in config.problems(raw) if text not in known]
    if new:
        raise ValueError("; ".join(new))
    path = paths.agents_file()
    paths.private_dir(path.parent)
    new_file = path.with_name(path.name + ".new")
    try:
        paths.private_file(new_file, json.dumps(raw, indent=2) + "\n")
        os.replace(new_file, path)
    except OSError:
        try:
            new_file.unlink()
        except OSError:
            pass
        raise
    return path


def command_words(text, stdin=False):
    """A command line as typed -> its words, with {prompt} added as the last word unless it reads standard input."""
    words = split_command(text)
    if not words:
        raise ValueError("the command is empty")
    if stdin and any("{prompt}" in word for word in words):
        raise ValueError("--stdin is for a command with no {prompt} word; this one has it, so the task would go on the command line")
    if not stdin and not any("{prompt}" in word for word in words):
        words.append("{prompt}")
    return words


def add_agent(name, preset=None, cmd=None, cmd_edit=None, stdin=False, force=False, cwd=None, needs_cwd=False):
    """Add one agent to agents.json, after the ones already there. Returns lines to print. Raises ValueError.

    Give a preset, or cmd (and cmd_edit to let it take edit tasks). The other agents are left
    as they are, and so is the failover order; --force replaces an agent of the same name in place.
    """
    if bool(preset) == bool(cmd):
        raise ValueError("give --preset NAME or --cmd 'command and arguments' (one of them)")
    if cmd_edit and preset:
        raise ValueError("--cmd-edit goes with --cmd; a preset brings its own edit command")
    name = name or preset
    if not name:
        raise ValueError("give the agent a name: minion-agents agent add NAME --cmd '...'")
    if name.startswith("$") or name != name.strip():
        raise ValueError(f"{name!r} is not a usable agent name")
    before = read_raw()
    raw = json.loads(json.dumps(before))  # a copy, so `before` stays what the file says
    if name in raw and not force:
        raise ValueError(f"{name} is already in agents.json; run again with --force to replace it, "
                         f"or `minion-agents agent edit`")
    if preset:
        known = presets()
        if preset not in known:
            raise ValueError(f"no preset {preset!r}; the presets are {', '.join(known)}")
        lists = raw.setdefault(LISTS, {}) if known[preset].get("lists") else {}
        for list_name, words in known[preset].get("lists", {}).items():
            if lists.get(list_name, words) != words:
                raise ValueError(f"{LISTS}.{list_name} is already in agents.json with other words, and the "
                                 f"{preset} preset needs its own; rename yours, or add the agent by hand")
            lists[list_name] = words
        spec = dict(known[preset]["agent"])
    else:
        spec = {"cmd": command_words(cmd, stdin)}
        if cmd_edit:
            spec["cmd_edit"] = command_words(cmd_edit, stdin)
        spec["reply"] = "stdout"
    if cwd is not None:  # an empty one is refused when the file is checked, not dropped
        spec["cwd"] = cwd  # as typed: ~ is expanded when a task starts, so the file works for whoever reads it
    if needs_cwd:
        spec["needs_cwd"] = True
    replaced = name in raw
    raw[name] = spec
    path = write_raw(raw, before)
    level = "read and edit" if spec.get("cmd_edit") else "read only"
    return [f"{'replaced' if replaced else 'added'} {name} in {path} ({level})",
            "next: minion-agents doctor                # checks that its program is installed",
            "      minion-agents agents --expanded     # shows the commands it will run"]


def remove_agent(name):
    """Take one agent out of agents.json. Returns lines to print. Raises ValueError."""
    before = read_raw()
    if name not in before or name.startswith("$"):
        names = [n for n in before if not n.startswith("$")]
        raise ValueError(f"{name} is not an agent in agents.json" + (f"; the agents are {', '.join(names)}" if names else ""))
    raw = {key: value for key, value in before.items() if key != name}
    if not [n for n in raw if not n.startswith("$")]:
        raise ValueError(f"{name} is the only agent, and agents.json needs at least one; add another first")
    path = write_raw(raw, before)
    return [f"removed {name} from {path}"]


def open_tasks(conn, name):
    """The tasks still waiting for or running on this agent: rows with id and title, oldest first."""
    return conn.execute("SELECT id, title FROM tasks WHERE assignee = ? AND status IN ('ready', 'running', 'blocked') "
                        "ORDER BY created_at", (name,)).fetchall()


def edit_agents():
    """Open agents.json in the person's editor, then check it. Returns (lines to print, number of errors)."""
    path = paths.agents_file()
    if not path.exists():
        raise ValueError(f"no {path} yet; run `minion-agents init` or `minion-agents agent add` first")
    editor = os.environ.get("VISUAL") or os.environ.get("EDITOR")
    if not editor:
        raise ValueError(f"set $EDITOR to the editor to open, or edit {path} yourself and run `minion-agents doctor`")
    try:
        subprocess.call([*split_command(editor), str(path)])  # split_command keeps a Windows path's backslashes
    except OSError as err:
        raise ValueError(f"could not start {editor!r}: {err}") from err
    return doctor()
