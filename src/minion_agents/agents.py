"""agents.json: how to start each agent, its named word lists, hooks and edit roots."""
import string

from . import paths
from .db import BLOCKED, DONE, FAILED, LIMITED

LISTS = "$lists"  # the agents.json key that holds named word lists, spliced in where a command says "@name"
HOOKS = "$hooks"  # the agents.json key that holds commands the dispatcher runs when a task ends
ROOTS = "$roots"  # the agents.json key that lists the folders edit tasks may point at
HOOK_KINDS = (DONE, LIMITED, FAILED, BLOCKED)
HOOK_FIELDS = {"id", "title", "agent", "kind", "text"}  # placeholders a hook command may use


def expand(raw):
    """agents.json as loaded -> {name: spec} with every "@name" command word replaced by that list's words.

    {"$lists": {"name": ["word", ...]}, "NAME": {...}}. A list may not refer to
    another list. Raises ValueError for a list that does not exist or is not a
    list of strings, so the caller can say which.
    """
    if not isinstance(raw, dict):
        raise ValueError("agents.json must be an object")
    lists = raw.get(LISTS, {})
    if not isinstance(lists, dict):
        raise ValueError(f"{LISTS} must be an object of named lists")
    for name, words in lists.items():
        if not isinstance(words, list) or not all(isinstance(w, str) for w in words):
            raise ValueError(f"{LISTS}.{name} must be a list of strings")
        for word in words:
            if word.startswith("@") and word[1:] in lists:
                raise ValueError(f"{LISTS}.{name}: a list may not use another list ({word})")
    agents = {}
    for name, spec in raw.items():
        if name.startswith("$"):
            continue  # $lists, $hooks: settings, not agents
        if isinstance(spec, dict):
            spec = dict(spec)
            for key, command in spec.items():
                if key.startswith("cmd") and isinstance(command, list):
                    spec[key] = splice(command, lists, f"{name}.{key}")
        agents[name] = spec
    return agents


def uses_model(spec):
    """Whether any of the agent's commands has a {model} word, so a task may choose the model it runs."""
    return any(isinstance(command, list) and any(isinstance(w, str) and _has_model(w) for w in command)
               for key, command in spec.items() if key.startswith("cmd"))


def _has_model(word):
    try:
        return any(field == "model" for _, field, _, _ in string.Formatter().parse(word))
    except ValueError:  # a stray brace: the shape check says so
        return False


def splice(command, lists, where=""):
    words = []
    for word in command:
        if isinstance(word, str) and word.startswith("@") and len(word) > 1:
            if word[1:] not in lists:
                raise ValueError(f"{where}: no list named {word[1:]!r} in {LISTS}")
            words.extend(lists[word[1:]])
        else:
            words.append(word)
    return words


def hooks_of(raw, lists=None):
    """The validated "$hooks" of agents.json as loaded: {kind: [command words]}. Raises ValueError."""
    hooks = raw.get(HOOKS, {}) if isinstance(raw, dict) else {}
    if not isinstance(hooks, dict):
        raise ValueError(f"{HOOKS} must be an object with keys among {', '.join(HOOK_KINDS)}")
    lists = raw.get(LISTS, {}) if lists is None and isinstance(raw, dict) else (lists or {})
    out = {}
    for kind, command in hooks.items():
        if kind not in HOOK_KINDS:
            raise ValueError(f"{HOOKS}.{kind}: unknown; hooks are {', '.join(HOOK_KINDS)}")
        if not isinstance(command, list) or not command or not all(isinstance(w, str) for w in command):
            raise ValueError(f"{HOOKS}.{kind} must be a non-empty list of strings")
        out[kind] = splice(command, lists if isinstance(lists, dict) else {}, f"{HOOKS}.{kind}")
    return out


def roots_of(raw):
    """The validated "$roots" of agents.json as loaded: [folder, ...]. Raises ValueError."""
    roots = raw.get(ROOTS, []) if isinstance(raw, dict) else []
    if not isinstance(roots, list) or not all(isinstance(r, str) and r for r in roots):
        raise ValueError(f"{ROOTS} must be a list of folders")
    return roots


def outside_roots(folder, roots):
    """Why `folder` may not hold an edit task under these roots, or None when it may (or no roots are set)."""
    if roots and not any(paths.inside(folder, root) for root in roots):
        return f"{folder} is outside {ROOTS} in agents.json ({', '.join(roots)})"
    return None
