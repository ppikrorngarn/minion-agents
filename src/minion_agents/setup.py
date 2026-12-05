"""First-run help: `minion-agents init` writes a starter agents.json, `minion-agents doctor` checks the one you have."""
import json
import os
import shlex
import shutil
from importlib import resources
from pathlib import Path

from . import config, paths
from .agents import HOOKS, ROOTS
from .config import COMMAND_KEYS


def example_text():
    return resources.files("minion_agents").joinpath("agents.example.json").read_text()


def split_command(command):
    """Split a command line into words, honouring quotes. On Windows a backslash is part of a path, not an escape."""
    lex = shlex.shlex(command, posix=True)
    lex.whitespace_split, lex.commenters = True, ""
    if os.name == "nt":
        lex.escape = ""
    return list(lex)


def parse_agent(text):
    """'NAME=command words' -> (name, spec). {prompt} is added as the last word if the command has none."""
    name, sep, command = text.partition("=")
    name, words = name.strip(), split_command(command)
    if not sep or not name or not words:
        raise ValueError(f"--agent wants NAME='command and arguments', not {text!r}")
    if not any("{prompt}" in word for word in words):
        words.append("{prompt}")
    return name, {"cmd": words, "reply": "stdout"}


def init(agent_args=(), force=False):
    """Write agents.json where minion-agents looks for it. Returns lines to print.

    With no --agent it writes the annotated-by-example template (placeholder commands to replace).
    With --agent NAME='command ...' (repeatable) it writes just those agents, read-only, each
    answering on stdout. Never overwrites unless force. Raises ValueError for bad --agent text
    or an existing file without force; the command line turns that into its error message.
    """
    path = paths.agents_file()
    if path.exists() and not force:
        raise ValueError(f"{path} already exists; edit it, or run again with --force to replace it")
    if agent_args:
        text = json.dumps(dict(parse_agent(a) for a in agent_args), indent=2) + "\n"
    else:
        text = example_text()
    paths.private_dir(path.parent)
    paths.private_file(path, text)  # commands may carry flags a person would not show around
    kind = "your agents" if agent_args else "a template with placeholder agents"
    return [f"wrote {path} ({kind})",
            "next: edit it so each command starts your real agent, then run: minion-agents doctor",
            "      or add a ready-made one: minion-agents agent presets",
            "      the README's agents.json section explains every field"]


def _check_command(where, command):
    """The machine part of checking one command: its program must be runnable here. Returns the problem, or None."""
    programs = [command[0]]
    if Path(command[0]).name == "env":
        programs += _started_by_env(command[1:])  # the program env starts must be here too
    for program in programs:
        if not (shutil.which(program) or (Path(program).is_file() and Path(program).stat().st_mode & 0o111)):
            return f"{where}: cannot find the program {program!r} on PATH"
    return None


def _started_by_env(words):
    """The program in `env [options] [NAME=value ...] program ...`, as a list of one, or [] when there is none.

    Words after the program are the program's own, so the search stops at it. -u, -C and -S take a value.
    """
    words = iter(words)
    for word in words:
        if word in ("-u", "--unset", "-C", "--chdir", "-S", "--split-string"):
            next(words, None)
        elif not word.startswith("-") and "=" not in word:
            return [word]
    return []


def check_agents(agents):
    """[(level, text)] for each problem or confirmation. level is 'ok', 'warn' or 'error'.

    The shape of the file is checked by config.check_shape, the same checks dispatch and the UI
    run, one error line per problem so one run lists everything to fix. The machine checks (the
    programs on PATH, the folders that exist) still run for every agent and hook whose own shape
    is fine; only the broken entries are skipped.
    """
    cfg, by_entry = config.check_shape(agents)
    results = [("error", text) for texts in by_entry.values() for text in texts]
    if cfg is None:
        return results  # the file itself is unsound: no entry can be machine-checked
    broken = set(by_entry)

    def add(level, text):
        results.append((level, text))

    for root in cfg.roots:
        if not Path(root).expanduser().is_dir():
            add("warn", f"{ROOTS}: {root} is not a folder on this machine")
    if cfg.roots:
        add("ok", f"edit tasks may point inside: {', '.join(cfg.roots)}")
    hook_problems = 0
    for kind, command in cfg.hooks.items():
        if f"{HOOKS}.{kind}" in broken:
            continue
        problem = _check_command(f"{HOOKS}.{kind}", command)
        if problem:
            add("error", problem)
            hook_problems += 1
    if cfg.hooks and not hook_problems:
        add("ok", f"hooks: {', '.join(cfg.hooks)}")
    for name, spec in cfg.agents.items():
        if name in broken:
            continue
        problems = 0
        for key in COMMAND_KEYS:
            command = spec.get(key)
            if command is None:
                continue
            problem = _check_command(f"{name}.{key}", command)
            if problem:
                add("error", problem)
                problems += 1
        if spec.get("session") and not spec.get("cmd_resume"):
            add("warn", f"{name}: has a session pattern but no cmd_resume, so sessions are saved and never resumed")
        for read, edit in (("cmd", "cmd_edit"), ("cmd_resume", "cmd_edit_resume")):
            if spec.get(read) and spec.get(read) == spec.get(edit):
                add("warn", f"{name}: {read} and {edit} are the same command, so a read-only task gets "
                            f"what an edit task gets; give {read} the program's read-only flags")
        if spec.get("cwd") and not Path(spec["cwd"]).expanduser().is_dir():
            add("warn", f"{name}: cwd {spec['cwd']} is not a folder on this machine")
        timeout = spec.get("timeout")
        if not problems:
            stdin = [key for key in COMMAND_KEYS if spec.get(key) and not any("{prompt}" in w for w in spec[key])]
            add("ok", f"{name}: {'read and edit' if spec.get('cmd_edit') else 'read only'}, "
                      f"parallel {spec.get('parallel', 1)}"
                      f"{f', timeout {timeout:g}s' if timeout is not None else ''}"
                      f"{', starts in ' + spec['cwd'] if spec.get('cwd') else ''}"
                      f"{', only tasks with a folder' if spec.get('needs_cwd') else ''}"
                      f"{f', prompt on stdin for {chr(44).join(stdin)}' if stdin else ''}")
    if not shutil.which("git"):
        add("warn", "git is not on PATH, so --commit tasks will be skipped")
    return results


def doctor():
    """Check agents.json. Returns (lines to print, number of errors)."""
    path = paths.agents_file()
    if not path.exists():
        return [f"error: {path} does not exist; run: minion-agents init"], 1
    try:
        agents = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as err:
        return [f"error: {path} is not valid JSON: {err}"], 1
    results = check_agents(agents)
    lines = [f"checking {path}"] + [f"{level:>5}  {text}" for level, text in results]
    errors = sum(level == "error" for level, _ in results)
    lines.append("all good" if not errors else f"{errors} problem{'s' * (errors != 1)} to fix")
    return lines, errors
