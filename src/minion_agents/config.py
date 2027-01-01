"""Read agents.json once and check its shape: load_config() -> Config(agents, hooks, roots).

The dispatcher, the UI and doctor all go through here, so a file with a bad setting is refused
with a message naming the problem instead of crashing a run. What depends on this machine
(the program on PATH, the folders that exist) is doctor's job, not here.
"""
import json
import os
import re
import string
from collections import namedtuple

from . import paths
from .agents import HOOK_FIELDS, HOOKS, expand, hooks_of, roots_of, uses_model
from .limits import MAX_RUN_SECONDS

KNOWN_FIELDS = {"prompt", "cwd", "out", "board", "session", "model"}
COMMAND_KEYS = ("cmd", "cmd_edit", "cmd_resume", "cmd_edit_resume")

Config = namedtuple("Config", "agents hooks roots")


class ConfigError(ValueError):
    """agents.json is missing, is not JSON, or a setting has the wrong shape. The message says which."""


def load_config():
    """Read agents.json where minion-agents looks for it, once, and check it. Raises ConfigError.

    agents keeps the failover order and has every "@name" command word replaced by that list's
    words; hooks are the commands to run when a task ends; roots the folders edit tasks may
    point at. A missing file, bad JSON or a bad setting raises ConfigError with a plain message;
    cli turns that into the exit message.
    """
    path = paths.agents_file()
    if not path.exists():
        raise ConfigError(f"no {path}: run `minion-agents init` to write one, then describe your agents")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))  # JSON is UTF-8 whatever this machine's own encoding is
    except ValueError as err:
        raise ConfigError(f"{path} is not valid JSON: {err}") from err
    try:
        return parse(raw)
    except ConfigError as err:
        raise ConfigError(f"{path}: {err} (minion-agents doctor explains)") from err


def parse(raw):
    """agents.json as loaded -> Config(agents, hooks, roots), with every setting checked for shape.

    Raises ConfigError naming everything wrong, joined into one message. The checks here do not
    depend on the machine, so dispatch, the UI and doctor share them; doctor adds the machine
    checks on top.
    """
    cfg, by_entry = check_shape(raw)
    found = [text for texts in by_entry.values() for text in texts]
    if found:
        raise ConfigError("; ".join(found))
    return cfg


def problems(raw):
    """Every shape problem in agents.json, one message per bad setting, for every agent and hook.

    [] when the shape is good. parse() refuses the file when this list is not empty; doctor
    prints one error line per message, so one run says everything there is to fix.
    """
    _cfg, by_entry = check_shape(raw)
    return [text for texts in by_entry.values() for text in texts]


def check_shape(raw):
    """Expand agents.json once and check every entry: (Config or None, {entry: [message, ...]}).

    Config is None when the file itself is unsound (not an object, no agents, a bad $lists,
    $hooks or $roots); that problem sits under the key None. Otherwise each broken agent name
    or "$hooks.kind" maps to its messages. Entries with no problems are absent, so doctor can
    run the machine checks for just the entries whose own shape is fine.
    """
    if not isinstance(raw, dict) or not [n for n in raw if not n.startswith("$")]:
        return None, {None: ["agents.json must be an object with at least one agent"]}
    try:
        agents, hooks, roots = expand(raw), hooks_of(raw), roots_of(raw)
    except ValueError as err:
        return None, {None: [str(err)]}
    found = {}
    for kind, command in hooks.items():
        texts = placeholder_problems(command, HOOK_FIELDS, f"{HOOKS}.{kind}",
                                     "; hooks know " + ", ".join("{" + f + "}" for f in sorted(HOOK_FIELDS)))
        if texts:
            found[f"{HOOKS}.{kind}"] = texts
    for name, spec in agents.items():
        texts = agent_problems(name, spec)
        if texts:
            found[name] = texts
    return Config(agents, hooks, roots), found


def full_path(folder):
    """Whether a folder as written means one place wherever the dispatcher runs: ~ or a full path.

    On Windows that takes a drive too: \\notes is the notes folder of whichever drive the dispatcher is on.
    """
    folder = os.path.expanduser(folder)
    return os.path.isabs(folder) and (os.name != "nt" or bool(os.path.splitdrive(folder)[0]))


def agent_problems(name, spec):
    """One agent's shape problems: cmd a list of strings, parallel a whole number of 1 or more, timeout and reply sane."""
    if not isinstance(spec, dict) or not isinstance(spec.get("cmd"), list) or not spec["cmd"]:
        return [f'{name}: needs a "cmd" list']
    found = []
    for key in COMMAND_KEYS:
        command = spec.get(key)
        if command is None:
            continue
        if not isinstance(command, list) or not command or not all(isinstance(w, str) for w in command):
            found.append(f"{name}.{key}: must be a list of strings")
            continue
        found += placeholder_problems(command, KNOWN_FIELDS, f"{name}.{key}")
    if "model" in spec and not (isinstance(spec["model"], str) and spec["model"].strip()):
        found.append(f"{name}: model must be a model name, not {spec['model']!r}")
    elif "model" in spec and spec["model"].startswith("-"):
        found.append(f"{name}: model must be a model name, not the option {spec['model']!r}")
    elif uses_model(spec) and "model" not in spec:
        found.append(f'{name}: a command uses {{model}}, so the agent needs a default "model" for tasks that name none')
    reply = spec.get("reply", "stdout")
    if not (reply in ("stdout", "file") or (isinstance(reply, str) and reply.startswith("json:") and len(reply) > 5)):
        found.append(f"{name}: reply must be stdout, file or json:<key>, not {reply!r}")
    if reply == "file" and not any(isinstance(w, str) and "{out}" in w for w in spec["cmd"]):
        found.append(f'{name}: reply is "file" but cmd never uses {{out}}')
    parallel = spec.get("parallel", 1)
    if isinstance(parallel, bool) or not isinstance(parallel, int) or parallel < 1:
        found.append(f"{name}: parallel must be a whole number of 1 or more, not {parallel!r}")
    if "cwd" in spec and not (isinstance(spec["cwd"], str) and spec["cwd"].strip()):
        found.append(f"{name}: cwd must be a folder, not {spec['cwd']!r}")
    elif "cwd" in spec and not full_path(spec["cwd"]):
        found.append(f"{name}: cwd must be a full path or start with ~, not {spec['cwd']!r}; "
                     f"a relative folder would depend on where the dispatcher runs")
    if "needs_cwd" in spec and not isinstance(spec["needs_cwd"], bool):
        found.append(f"{name}: needs_cwd must be true or false, not {spec['needs_cwd']!r}")
    if spec.get("needs_cwd") is True and "cwd" in spec:
        found.append(f"{name}: cwd and needs_cwd do not go together; with a usual folder the agent never lacks one")
    timeout = spec.get("timeout")
    if timeout is not None and (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                                or not 0 < timeout <= MAX_RUN_SECONDS):  # json reads NaN and Infinity as numbers
        found.append(f"{name}: timeout must be a number of seconds above 0, up to {MAX_RUN_SECONDS}, not {timeout!r}")
    if spec.get("session"):
        try:
            if re.compile(spec["session"]).groups < 1:
                found.append(f"{name}: the session pattern needs one (group) that captures the ID")
        except (re.error, TypeError) as err:
            found.append(f"{name}: bad session pattern: {err}")
    usage = spec.get("usage")
    if usage is not None:
        if not isinstance(usage, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in usage.items()):
            found.append(f"{name}: usage must be an object of label: pattern, not {usage!r}")
        else:
            for label, pattern in usage.items():
                try:
                    if re.compile(pattern).groups < 1:
                        found.append(f"{name}: usage.{label} needs one (group) that captures the figure")
                except re.error as err:
                    found.append(f"{name}: usage.{label}: bad pattern: {err}")
    return found


def placeholder_problems(command, known, where, hint=""):
    """Every {word} in a command must be one the dispatcher fills in; a literal brace is written doubled.

    Returns one message per bad word, so one pass says everything wrong with the command.
    """
    found = []
    for word in command:
        try:
            fields = {f for _, f, _, _ in string.Formatter().parse(word) if f is not None}
        except ValueError as err:
            found.append(f"{where}: {word!r}: {err} (write a literal brace as {{{{ or }}}})")
            continue
        for field in sorted(fields - known):
            found.append(f"{where}: unknown placeholder {{{field}}}{hint}")
    return found
