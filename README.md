# minion-agents

A shared task board for a team of AI agents on one machine.

No agent is the orchestrator. Tasks, notes and results live in one SQLite
file, so any agent can pick up where another stopped. A small dispatcher,
which is plain code and uses no tokens, starts an agent for each ready task
and moves the task to another agent when one fails or runs out of tokens.

The board and dispatcher use only the standard library. The full-screen UI uses [Textual](https://textual.textualize.io/). Needs Python 3.10 or newer, or use the single-file app from a Release, which needs nothing.

![minion-agents ui: approve a held task, start a dispatcher pass, read a result as Markdown, flip it back to its brief with b, compare a fan-out, add a task, add an agent from a preset](docs/ui.gif)

## Install

With [uv](https://docs.astral.sh/uv/) (recommended) or pipx, straight from the repository:

```bash
uv tool install git+https://github.com/ppikrorngarn/minion-agents       # or: pipx install git+https://github.com/ppikrorngarn/minion-agents
minion-agents --version
```

Upgrading from `nextrunner` (this tool's former name): stop its dispatcher, run
`uv tool uninstall nextrunner`, install as above, and rename any `NEXTRUNNER_*` variable to
`MINION_AGENTS_*` (a leftover one stops every command until it is renamed). The first command then moves
the board, agents.json and log to their new folders. Replace an old LaunchAgent with
[examples/minion-agents.dispatch.plist](examples/minion-agents.dispatch.plist).

Without Python: download the file for your machine from the latest
[Release](../../releases) (`minion-agents-macos-arm64`, `minion-agents-macos-x64`,
`minion-agents-linux-x64`, `minion-agents-linux-arm64`, `minion-agents-windows-x64.exe`),
make it executable, and put it on your PATH. The files are not signed: on
Windows, SmartScreen asks once (More info, then Run anyway); on macOS the
first run is blocked, so allow it once with:

```bash
xattr -d com.apple.quarantine ./minion-agents-macos-arm64
```

To work on minion-agents itself: clone it, then `uv tool install -e .` gives you a
`minion-agents` command that follows your checkout.

## Quick start

```bash
minion-agents where                           # which files it uses; see "Where the files live"
minion-agents init                            # writes a starter agents.json; edit it (or: minion-agents init --agent mybot='mybot run')
minion-agents agent add --preset codex        # or add a ready-made agent; `minion-agents agent presets` lists them
minion-agents doctor                          # checks that every agent's program exists and the settings make sense
minion-agents add "Summarise the open issues" --body "Details here"
minion-agents add "Review the change" --body-file brief.md      # a long brief from a file (or - for stdin)
minion-agents add "Review the change" --body-file brief.md --to agent-a --to agent-b   # a second opinion: one task per agent
minion-agents compare <id>                                       # their answers, one under another
minion-agents dispatch
minion-agents list --all
minion-agents list --since 2026-10-06 --until 2026-10-06   # what changed that day, done tasks included
minion-agents status               # the board as text
minion-agents ui                   # the board full screen
```

Two tasks and one dispatcher pass. agent-a is out of tokens, so the dispatcher
rests it and hands the task to agent-b:

![Two tasks are added and dispatched; agent-a hits its usage limit, rests, and agent-b takes the task; show prints the result and every event](docs/cli.gif)

A second opinion: the same brief to two agents, then their answers one under another:

![A task added with --to agent-a --to agent-b becomes two tasks; after dispatch, compare prints both answers](docs/fanout.gif)

`status` prints open tasks and tasks finished in
the last hour, how long ago each one last had an event, how much claim time
is left, which agents are resting, and the five latest events. A running task
with no event for 15 minutes is marked `STALE` (change it with `--stale
MINUTES`). It is plain text, so agents and scripts can read it; use `minion-agents ui` to watch the
board live.

`minion-agents ui` is the same board full screen, and you can act on it. The task list is on the
left and the selected task on the right: who holds it and for how long, its result, or its brief
while there is no result yet (rendered as Markdown, tables included), and its events with colour
by kind. When a finished task has both, `b` swaps the result for the brief it came from. In a
terminal narrower than 110 columns the detail pane moves under the list.

| Key | Does |
|---|---|
| ↑ ↓ (or j k) | Move between tasks |
| b | On the right pane: swap between a finished task's result and the brief it was given |
| Enter | Open the task full screen, in the same colours: the whole brief and result as Markdown and every event, kept up to date while it runs; Esc or ← goes back, q quits |
| / | Filter by title, agent, id or state. Enter keeps the filter, Esc clears it |
| a | Add a task in a form: title, agent, strict, level (read, edit, commit), folder, brief; Ctrl+S adds, Esc cancels |
| f | Add a follow-up to the selected task (same agent, resumes its session; same folder unless you give one) |
| y | Approve the selected task if it was added held, so an agent may take it |
| x | Cancel the selected task if nobody is running it; o reopens it |
| o | Reopen the selected task |
| D (Shift+d) | Delete the selected task for good, with its events and run logs, after you type `yes`; a running task is left alone |
| d | Start a dispatcher pass in the background (asks for `--jobs`); output goes to the dispatch log |
| p | Pause an agent for some minutes, or resume it (a form with Pause and Resume buttons); a minutes value that is not a number above 0, up to 100000, is refused with a toast |
| A (Shift+a) | The agents in `agents.json`: `a` adds one (from a preset or a command of your own, with its folder rule), `r` removes the highlighted one after you type `yes` and says how many open tasks were for it, `e` opens the file in your editor and runs `doctor` when you close it |
| t | Switch between open tasks plus the last hour, and every task |
| Ctrl+P | Command palette, including themes. The theme and the `t` choice are remembered in `ui.json` next to `agents.json` |
| q | Quit. A dispatcher started from the UI keeps running |

The top shows a count chip for each state (● running, ◐ stale, ◌ expired, ○ ready, ✗ blocked,
✓ done) and each agent as up with its runs against its `parallel` limit, or resting with the
time left. A toast appears when a task finishes, blocks or goes stale. A yellow `sandbox` chip
shows when `MINION_AGENTS_HOME` or another file override is active, so you know it is not your real board.

## Where the files live

`minion-agents where` prints them. Each is found the first way that applies: its own variable
(`MINION_AGENTS_DB`, `MINION_AGENTS_AGENTS`, `MINION_AGENTS_LOG`), then `MINION_AGENTS_HOME` (one folder for all three, or
`minion-agents --home DIR ...`), then the platform default:

| | `agents.json` | `board.db` | `dispatch.log` |
|---|---|---|---|
| macOS | `~/Library/Application Support/minion-agents` | same | `~/Library/Logs/minion-agents` |
| Linux | `$XDG_CONFIG_HOME/minion-agents` (`~/.config`) | `$XDG_DATA_HOME/minion-agents` (`~/.local/share`) | `$XDG_STATE_HOME/minion-agents` (`~/.local/state`) |
| Windows | `%APPDATA%\minion-agents` | `%LOCALAPPDATA%\minion-agents` | same as the board |

## Trying things out without touching your real board

```bash
. dev/env.sh                     # MINION_AGENTS_HOME=.sandbox, with two fake agents that cost nothing
minion-agents add "try it" --to agent-a   # put [fail], [limit] or [slow] in a title to make the fake agent misbehave
minion-agents dispatch && minion-agents list --all
```

Delete `.sandbox/` to start over. The tests do the same on their own: `tests/__init__.py`
points `MINION_AGENTS_HOME` at a temporary folder before anything runs.

## Working the board by hand

Any agent with a shell, or a person, can use the board directly:

```bash
minion-agents next --as NAME                 # take the oldest free task, prints a token
minion-agents note <id> --as NAME "text"     # leave a checkpoint
minion-agents beat <id> --as NAME [--token T]   # extend the claim
minion-agents done <id> --as NAME --result "text" [--token T]
minion-agents release <id> --as NAME --reason "text" [--token T]
```

`claim` and `next` print a token for that claim. Pass it with `--token` to
`beat`, `done` and `release` so they act only while that exact claim holds.
Without `--token` they check the agent name only. Keep the token and pass
it whenever you took the task by hand and the work could outlast the claim:
if the claim expires and someone takes the task again, even under your
name, your `done` is refused instead of overwriting their work. `note`
takes no token. An agent started by the dispatcher gets no token and does
not need one; the dispatcher holds the claim and finishes the task.

Run `minion-agents --help` for every command. Set `MINION_AGENTS_AGENT` to skip
`--as`.

Inside a run the dispatcher started (`MINION_AGENTS_RUN` is set to the task's
ID), the commands that are a person's call are refused: `ok`, `reopen`,
`cancel`, `delete`, `down`, `up`, `init` and `agent`. An edit task added from there is held for
`minion-agents ok` and must stay inside the running task's folder. See "Safety".

## How tasks move

- A task is `ready`, `running`, `done`, `blocked` or `cancelled`.
- **Task IDs** look like `t_0e8d4ba639`: six base-36 digits of seconds
  since 2026 (so IDs sort by creation time) and four random ones. Two IDs
  can only match within the same second; `add` then draws again.
- **Claims.** Only one agent can claim a task. A claim expires after its
  time limit (15 minutes unless you pass `--ttl SECONDS`, which takes a number
  above 0, up to 3000000000). An expired claim counts as
  free, so the work of an agent that died can be taken by another.
  Every claim gets its own token. If a claim expires and is taken again,
  even under the same name, the old holder's token no longer works, so it
  cannot finish, extend or release the newer claim. The dispatcher always
  uses the token and reports a refused result as dropped.
- **Notes.** Every note and failure stays on the task. The next agent to
  take it is shown all of them, so write a note whenever you reach a
  checkpoint. When you add a task for longer work, say in the brief that
  the agent should leave a `note` at each checkpoint (state, evidence,
  next step), so a stopped run leaves more than an empty result.
- **`--to NAME`** means the task is for that agent first. Other agents take
  it only if that agent fails. Add `--strict` to never reroute.
- **Split bigger work.** Plan the steps, then add one task per step and read
  each reply before adding the next. Research can be a step too: give it to
  another agent as a read-only task to save the planner's tokens. Each step can
  go to a different agent, and `--follow ID` passes on the earlier result.
- **Fan-out.** `--to` given twice or more makes one strict task per agent,
  all with the same brief, grouped as a fan-out (`--after` applies to every
  task of the group). `minion-agents compare <id>` prints
  every answer in the group one under another (`--json` for scripts). A
  fan-out cannot follow an earlier task, since a follow-up continues one
  agent's session.
- **Fill a brief file.** `--fill KEY=VALUE` replaces `{KEY}` in the brief
  (`@PATH` takes the value from a file). `add` refuses a brief with a
  `{PLACEHOLDER}` that no `--fill` names, so a template is never sent half
  filled. Braces inside a value are left as they are.
- **Edit needs a folder.** `--edit` and `--commit` are refused without
  `--cwd` (or `--follow` of a task that has one, which it inherits): an agent that may change
  files must be told where. The folder is stored with `~` expanded and
  made absolute, so a relative `--cwd` means the folder you typed it in,
  not the one the dispatcher later runs in.
- **Cancel.** `minion-agents cancel <id> [--reason TEXT]` takes a task off the board
  for good when it is ready (held or not), blocked, or its run died. A task
  someone is running is left alone unless you add `--stop`: the dispatcher that
  runs it then stops the agent within seconds, with what it started, as at a
  timeout. That is not a failure, so nobody tries the task again and no hook
  runs. Files the agent changed so far stay changed, and nothing is committed.
  Such a task can be reopened after 10 seconds, when the old run is gone. A
  task taken by hand only leaves the board: whoever holds it cannot finish it. Cancelled
  tasks leave `list` and the open board like done ones (`--all`, `--since`
  and `t` in the UI still show them), and `minion-agents reopen` brings one back. The
  first time a board made before this command is opened, its tasks table is
  rebuilt to allow the new status, and a copy named `board.db.before-cancel`
  is left next to it.
- **Delete.** `minion-agents delete <id> [<id> ...]` removes tasks for good: the
  task, its events and its `runs/<id>` traces. There is no undo; use `cancel`
  to take a task off the board and keep its history. `--finished` takes every
  done and cancelled task, `--all` every task, and `--before DATE` (with either)
  only those last changed before that date. It lists the tasks and asks
  before deleting; `--yes` skips the question, and is needed when there is no
  terminal to ask in. `--dry-run` only lists them. A task someone is running is
  kept, and so is a task that a kept task `--follow`s, since a follow-up shows
  its earlier task's result; to delete a follow chain, name every task in it.
  A task that a kept task waits on with `--after` is kept the same way.
  Each kept task is named with the reason. Tasks of a fan-out group are not
  kept together: delete one and `compare` shows the others without it. A
  dispatcher pass that had listed a deleted task skips it, and a run that
  outlives its claim and finishes after its task was deleted is dropped. If a
  run-log folder cannot be removed, the task is still deleted and a warning
  names the folder. One case leaves a folder behind: a dispatcher stopped
  (Ctrl+C) while running a task that was deleted meanwhile; remove that
  `runs/<id>` folder by hand. An agent inside a dispatched run may not delete.
- **Held for approval.** `minion-agents add --hold` makes a task that nobody may
  take, not the dispatcher, not `next`, not `claim`, until a person runs
  `minion-agents ok <id>` (or presses `y` on it in `minion-agents ui`). Use it when an agent
  drafts work that acts outside the machine, such as a message to post: the
  draft goes on the board held, you read it, and your `ok` is an `approved`
  event on the task with a fingerprint of the brief it covered. A held task
  shows as `held`. If the task changed since it was added, `ok` is refused:
  cancel it and add it again.
- **Approvals.** A task that may change something (`--edit`, `--commit`) runs
  only with an approval, a file in the `approvals` folder next to the board.
  `add` leaves one when you add the task, `ok` when you release a held one, and
  `reopen` when you want it run again. It covers the task's text, agent, model,
  folder and level as they were, and one finished run. The dispatcher, `next`
  and `claim` put a task without one on hold, so a person decides. An agent
  that cannot write that folder, as under `examples/confine.sh`, can approve
  nothing, whatever it writes to the board; one with an unlimited shell can
  still run `minion-agents ok`.
- **Lanes.** A task for a name that has no entry in `agents.json` is left
  alone by the dispatcher. Someone pulls it with `next --as NAME`.
- **Read or edit.** A task is read-only unless you add it with `--edit`.
  An edit task lets the agent change files in the task's folder (`--cwd`).
- **Commit.** Add a task with `--commit` (it implies `--edit`) and the
  dispatcher commits what the agent changed once it finishes, so the agent
  needs no write access to `.git`. See below.

## The dispatcher

`minion-agents dispatch` makes one pass. `minion-agents dispatch --loop 30` keeps
running, one pass every 30 seconds.

`minion-agents dispatch --jobs 3` runs up to 3 tasks at once (default 1, one at a
time). One agent never runs two tasks at the same moment: a task for a busy
agent waits for it, and a task for anyone goes to the next free agent. Claims,
tokens, failover and rests work the same as with one job. A pass ends when
every run it started has finished.

To let one agent run several tasks at once, give it `"parallel": N` in
`agents.json` (default 1). `--jobs` still caps the total. Several runs of one
agent share its usage limit, so they can run it out sooner, and edit tasks in
the same folder can get in each other's way.

For each free task it picks the agent the task is for, or else the first
available agent in `agents.json` order. Then:

| What happened | What the dispatcher does |
|---|---|
| The agent replied | Stores the reply word for word and marks the task done |
| Busy error (the model is at capacity, overloaded, HTTP 429) | Rests that agent for 2 minutes and gives the task to the next agent. A task with no one else to go to waits inside the pass and is retried when the rest ends, resuming the agent's session. Three busy errors from one agent in a pass count as a quota error. This does not count against the task |
| Quota, credits or login error | Rests that agent for 30 minutes and gives the task to the next agent. A task with no one else to go to is left for the next pass; the dispatcher says until when. This does not count against the task |
| Any other failure | Records the error and tries the next agent |
| Every agent that may take it failed it | Marks the task blocked. `minion-agents reopen <id>` puts it back |
| An edit task, and no agent has an edit command | Marks the task blocked |

Busy, quota and login errors are looked for in the last 3 lines of each output stream only (1000 characters at most,
stack traces left out), since what an agent printed before that is its work, which may talk about quotas too. On macOS
and Linux, a run that was killed is never taken for one.

A task someone claimed by hand while the pass was looking at it is left to its new holder, not marked blocked. If the board file is locked when a run's result is written, the dispatcher says so and carries on with the other runs; that task keeps its claim until it expires and a later pass retries it.

Several loops may share a board, each with an `agents.json` of its own
(`MINION_AGENTS_AGENTS`). Each loop says on the board which agents it can start, and
a task for anyone is blocked only when no agent of any running loop may still take it.
A task for a named agent stays with the loops that have that agent in their
`agents.json`, also when it fails or rests. A loop that stops is counted on for 2 more minutes, and a loop
blocks nothing in its first 2 minutes, so loops can be restarted one by one. A pass
without `--loop` says nothing, since it may not come back.

`minion-agents agents` shows who is resting and why: the line of the agent's output
that matched. `minion-agents up NAME` and `minion-agents down NAME` change that by hand.
`down` takes only an agent in `agents.json`, so a typo is refused instead of resting
a name nobody starts; `up` also takes a name with a rest row on the board, so a row
left by an agent removed from `agents.json` (or an old typo) can be cleared.
`down --minutes` takes a number above 0, up to 100000 (about 69 days), and is 30
unless you pass it.

### Commits for `--commit` tasks

Before the run, the dispatcher notes which files in the folder's git
repository already have changes. After a successful run it commits only the
files that were clean before and changed during the run:

- The message is the reply's last `COMMIT: <summary>` line (the prompt asks
  for one), or else the task title. The body names the task and the agent.
- A file that already had changes before the run is left uncommitted and
  named on the board, because the agent's change cannot be told apart from
  what was already there.
- Anything you had staged stays staged and out of the commit.
- A failed run commits nothing. A folder outside a git repository is skipped.
  If a git command fails or takes more than 30 seconds (a stale `index.lock`,
  for example), the commit is skipped too, and the event says why.
- It never pushes. Git hooks and `core.fsmonitor` are off for the
  dispatcher's own git commands, because the agent worked inside the
  repository and could have written them; they would run as you, outside the
  agent's sandbox. A run that changed `.git/config` commits nothing, and the
  board says so. Neither does a repository whose own git config names a filter
  (other than Git LFS) or a signing program; see "Safety".

The outcome is a `commit` event on the task (`minion-agents show <id>`). Two
`--commit` tasks in the same repository at the same time (`--jobs` above 1)
can pick up each other's files, so run those one at a time.

### What a run printed

Every run the dispatcher starts leaves a `run` event on the task: how long
it took, the exit code, any usage figures, and the path of a trace file
holding everything the agent printed on both streams, with the command and
folder it was started with. Traces live in `runs/<task id>/<attempt>-<agent>.log`
next to the board (`minion-agents where` shows the folder). `minion-agents show <id>` prints
the event; open the file when a reply looks thin or a run failed for no
clear reason. `minion-agents delete` removes a task's traces with the task; otherwise
nothing deletes them, and you can remove the `runs` folder when you like.

Usage figures come from an optional `usage` key on the agent: an object of
label to regular expression, each with one group, matched against the
run's output. For an agent that reports cost and turns as JSON:

```json
"usage": {"cost": "\"total_cost_usd\":\\s*([0-9.]+)", "turns": "\"num_turns\":\\s*(\\d+)"}
```

gives `run  41s exit=0 cost=0.0312 turns=7 log=...`. `minion-agents doctor` checks
the patterns. Figures are whatever the agent reports; minion-agents adds nothing up.

### Hooks: hear when a task ends

Add `"$hooks"` to `agents.json` and the dispatcher runs a command of yours
after a task is `done`, `limited`, `failed` or `blocked`, once the board is
written. `{id}`, `{title}`, `{agent}`, `{kind}` and `{text}` (the result,
reason or error, cut to 500 characters) are filled in. A macOS notification
for finished tasks and a spoken line when an agent rests:

```json
{
  "$hooks": {
    "done": ["osascript", "-e", "display notification \"{title}\" with title \"minion-agents: {agent} done\""],
    "limited": ["say", "{agent} is resting"]
  },
  "NAME": { "cmd": ["..."] }
}
```

Hooks are for telling a person. Output is ignored, a hook has 15 seconds,
and one that fails is noted on the task as a `hook` event and never counts
against the task. `minion-agents doctor` checks the programs and placeholders.
Nothing runs unless you add the key.

`{title}` and `{text}` are what the task and the agent said, so treat them
as data: give each its own word in the command, as above, rather than
pasting it into a script or a shell line that the hook's program will parse.
In the `osascript` example the title sits inside an AppleScript string, so a
title with a double quote in it ends the string early; a safer notifier
takes the text as an argument of its own.

## Running the dispatcher all the time (macOS)

`examples/minion-agents.dispatch.plist` is a LaunchAgent template that runs
`minion-agents dispatch --loop 30` at login and restarts it if it exits. Nothing
installs it for you.

Install:

```bash
cp examples/minion-agents.dispatch.plist ~/Library/LaunchAgents/local.minion-agents.dispatch.plist
# edit every /PATH/TO/... in the copy, including PATH for your agent programs
plutil -lint ~/Library/LaunchAgents/local.minion-agents.dispatch.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.minion-agents.dispatch.plist
launchctl print gui/$(id -u)/local.minion-agents.dispatch | grep -E 'state|pid'
```

Stop and remove:

```bash
launchctl bootout gui/$(id -u)/local.minion-agents.dispatch
rm ~/Library/LaunchAgents/local.minion-agents.dispatch.plist
```

`bootout` stops it until you bootstrap it again. Because of `KeepAlive`,
killing the process alone only makes launchd start a new one.

Log: the template sends the dispatcher's output and errors to `dispatch.log`
(`tail -f` it; `minion-agents where` shows the folder the UI uses). The file grows forever;
empty it with `: > dispatch.log` now and then.

Sleep: nothing runs while the Mac sleeps. The dispatcher and any agent it
started are frozen and carry on after wake. A claim's time limit keeps
counting during sleep, so a task that was running may show as expired and
free after a long sleep. The board then treats it like any other expired
claim, and the old run cannot finish it if a newer claim exists. The run
`--timeout` uses a clock that stops during sleep on macOS, so sleep does not
count against it. To keep tasks moving, keep the Mac awake (for
example `caffeinate -s` on power) or accept that work waits until wake.
The template runs only while you are logged in.

## Adding, removing and changing agents

Everything about an agent lives in `agents.json` (next section). These commands change
that file for you, one agent at a time, and leave the others as they are:

```bash
minion-agents agent presets                        # the ready-made agents
minion-agents agent add --preset codex             # add one, named after its preset
minion-agents agent add reviewer --preset claude   # or under a name of your own
minion-agents agent add mybot --cmd 'mybot run --read-only' --cmd-edit 'mybot run --write'
minion-agents agent remove mybot                   # lists the open tasks that were for it
minion-agents agent edit                           # opens agents.json in $VISUAL or $EDITOR, then runs doctor
minion-agents agents --expanded                    # every agent with the commands it will run
```

- **Presets** are entries for real programs, with the most restrictive flags the
  program has for read tasks and a second command for edit tasks:

  | Preset | Program | What limits it |
  |---|---|---|
  | `codex` | OpenAI Codex CLI | its sandbox: `read-only`, or `workspace-write` for edit tasks. The preset does not make the board's folder writable, so the agent usually cannot leave notes from inside a run |
  | `claude` | Claude Code | tool lists: what it may use, and what it may never use |
  | `opencode` | OpenCode | its permission settings, passed through `env` (not on Windows); shell commands in an edit task are not held to the task's folder |
  | `hermes` | Hermes Agent | its toolsets: `file` and `web` for read tasks, plus `terminal` for edit tasks. Hermes has no read-only file toolset, so a read task can still write files; hold it with a Hermes `pre_tool_call` hook that blocks `write_file` and `patch`. A wrapper around the command does not help, because Hermes runs its tools in a background process the dispatcher did not start. The terminal in an edit task is not held to the task's folder |
  | `pi` | Pi coding agent | its tool allowlist: `read`, `grep`, `find` and `ls`, plus `edit`, `write` and `bash` for edit tasks. The list also covers extension tools, so name any you need. `bash` in an edit task is not held to the task's folder |

  A preset is a starting point. Read what it wrote with `agents --expanded`, and
  check it against the version of the program you have: these programs change
  their flags.
- **Your own program**: `--cmd` is the command for read-only tasks. `{prompt}` is
  added as its last word unless the command has one, or you pass `--stdin` for a
  program that reads the task from standard input. Leave out `--cmd-edit` and the
  agent never gets an edit task.
- **Order** is failover order, and a new agent goes last. Move it with `agent edit`.
- `agent add` and `agent remove` write the whole file again with two-space
  indentation. Values and key order stay; your own line layout does not.
- **Permissions** are the flags inside each command, so changing what an agent may
  do is an edit of `cmd` (read tasks) or `cmd_edit` (edit tasks): `agent edit`,
  then `doctor`. If the agent has `cmd_resume` and `cmd_edit_resume`, change those
  the same way. `doctor` warns when the read and edit commands of an agent are the
  same command, because then a read-only task is not limited at all.
- `agent add --force` replaces an agent of the same name, in place.
- `agent add --cwd DIR` sets the folder the agent starts in when a read task
  names none (the `cwd` key, below). `agent add --needs-cwd` makes an agent
  that only takes a task with a folder of its own (`needs_cwd`).
- `agent remove` refuses to take out the last agent. Tasks still assigned to a
  removed agent wait, as in "Lanes" above; it names them so you can cancel or
  take them.

The same three are in the UI: press `A` on the board (see "The full-screen board").

An agent inside a dispatched run may not use `minion-agents agent`, on the command line or in the UI.

## agents.json

Key order is the failover order. `minion-agents dispatch`, the UI and `minion-agents doctor`
check the file the same way, so a bad setting is refused with a message naming the
problem instead of crashing a run; `doctor` also checks what depends on your machine
(the programs on PATH, the folders that exist).

```json
{
  "NAME": {
    "cmd": ["program", "--read-only", "{prompt}"],
    "cmd_edit": ["program", "--allow-edits", "{prompt}"],
    "reply": "stdout"
  }
}
```

- `cmd` runs read-only tasks. Give it the most restrictive flags the
  program has.
- `cmd_edit` runs tasks added with `--edit`. Leave it out and that agent
  never gets an edit task.

The board only chooses which command to run. The limits themselves come
from the flags you put in each command, so check what your programs can
enforce.

A long set of flags that several commands share, such as the tools an agent
may use, is written once as a named list and used by name:

```json
{
  "$lists": {
    "safe-tools": ["--allowedTools", "Read", "Grep", "Glob"]
  },
  "NAME": {
    "cmd": ["program", "@safe-tools", "{prompt}"],
    "cmd_edit": ["program", "@safe-tools", "--allow-edits", "{prompt}"]
  }
}
```

`@safe-tools` stands for the list's words, in place. A list may not use
another list. `minion-agents doctor` names a `@word` that has no list, and
`minion-agents agents --expanded` prints every command with the lists filled in.

Placeholders: `{prompt}` is the task text, `{cwd}` the folder the run starts in (the task's, or see `cwd` below),
`{out}` a temporary file path, `{board}` the folder holding the board file
(an agent needs write access there to leave notes). Think before you give it:
with `--home`, `MINION_AGENTS_HOME` or the macOS default, that folder also holds
`agents.json`, `checks` and `approvals`, so an agent that may write there may rewrite what every agent is
allowed to do, have the dispatcher run a command, or approve a task. The presets do not give it.

A command with no `{prompt}` word gets the task text on standard input
instead. Prefer that when the program reads its prompt from stdin: a prompt
on the command line is visible to every user on the machine, through `ps`,
for as long as the run lasts. `minion-agents doctor` says which commands use
stdin, and the trace keeps the text either way.

`reply` says where the agent's answer is:

- `stdout`: whatever the program prints.
- `file`: the content the program wrote to `{out}`.
- `json:<key>`: stdout is JSON and the answer is under `<key>`. A true
  `is_error` field counts as a failure.

A run fails when the exit code is not zero, the reply is empty, or the run
takes longer than the agent's `timeout`, or else `--timeout`, seconds.
A timed-out run is killed together with the processes the agent started
(its tools and shells), so nothing keeps working on the task's folder after
the task goes to another agent. Ctrl+C on the dispatcher (or a stop signal
from launchd) stops the running agents the same way.

Optional keys:

- `parallel`: how many tasks this agent may run at once (default 1); a whole
  number of 1 or more.
- `cwd`: the folder this agent starts in for a read task that names none, for
  example `"cwd": "~/notes"` (a full path, or one starting with `~`). A task's own `--cwd` always wins. Without it the
  agent starts in the board's folder. It never applies to an edit task: an
  edit task with no folder of its own still starts in the board's folder, so
  a default cannot widen what an edit task may change.
- `needs_cwd`: `true` for an agent that must never start without a folder
  named by the task. `minion-agents add --to NAME` without `--cwd` is refused,
  and so is the UI's add form; a task for anyone skips this agent when it has
  no folder, and is blocked if no other agent may take it. Not together with
  `cwd`. This is about what the dispatcher starts: an agent that takes a task
  by hand with `next --as` is not checked.
- `usage`: `{label: pattern}`; see "What a run printed".
- `model`: the model this agent runs when a task names none. Required when a
  command uses `{model}`; see "Choosing the model per task".
- `timeout`: seconds one run of this agent may take, up to 2000000 (about 23
  days, as for `dispatch --timeout`). It replaces
  `dispatch --timeout` for this agent, and the claim lasts a minute longer
  than it. Give a slow agent its own, for example `"timeout": 1800`,
  instead of raising the default for everyone.
- `session`: a regular expression whose first group is the agent's session
  or conversation ID in its output (stdout, then stderr). With `reply:
  stdout`, the reply is the text after the line where the ID was found.
- `cmd_resume` and `cmd_edit_resume`: the commands that continue a saved
  session, with `{session}` as its ID. Give them the same limits as `cmd`
  and `cmd_edit`, and check that the program keeps those limits when it
  resumes; some restore the old session's settings unless told otherwise.

A top-level `"$roots"` lists the folders an edit task may point at:

```json
{
  "$roots": ["~/code", "~/notes"],
  "NAME": { "cmd": ["..."] }
}
```

With it set, an edit or commit task with a `--cwd` outside every root is
refused by `minion-agents add` and the UI's add form alike, and one
that reaches the board anyway is blocked by the dispatcher instead of run.
Without it, any folder goes.

## Choosing the model per task

One agent can run several models of its program. Put `{model}` in its
commands and give it a default:

```json
"claude": {
  "cmd": ["claude", "-p", "--model", "{model}", "{prompt}"],
  "model": "sonnet"
}
```

A task runs the default unless it names another with `--model`:

```bash
minion-agents add "Hard design call" --to claude --model opus
```

Each program has its own model names, so `--model` goes with `--to`, and the
task stays with that agent: it never fails over to another one. `add` refuses
`--model` for an agent whose commands have no `{model}`. A `--follow` task
keeps the earlier task's model unless you give another or send it to another
agent. `show` and `list` print the model, and each `run` event records it. An
agent that hits a limit rests for all its models.

## Waiting for other tasks

`--follow` passes an earlier task's result and session on, but the new task
does not wait for it. `--after ID` does: the task cannot be taken, by the
dispatcher, `next` or `claim`, until every task it names is done. Give it
more than once to wait on several tasks.

```bash
minion-agents add "Write the migration" --edit --cwd ~/code/app
minion-agents add "Review the migration" --after t_0e8ea7858s --to claude
```

`add` refuses an ID that does not exist and one that is cancelled, since a
cancelled task never becomes done. `--after` works with `--follow`,
`--hold`, `--model`, `--to` and fan-out, where every task of the group
waits on the same tasks. A held task still needs `minion-agents ok` once its
dependencies are done. A waiting task shows as `waiting` in `list`, `show`
and the UI, with the tasks it waits on. If one of them is later cancelled or
blocked, the task stays waiting and `show` says so (`waiting: on t_x
(cancelled)`); `reopen` the dependency, or `cancel` the waiting task. A
dispatcher pass starts a task as soon as its dependencies finish, in the same
pass. Waiting on something outside the board, such as a merge, is what `--until`
is for (next section); a review is what `--hold` and `minion-agents ok` are for.

## Waiting on an outside check

`--until COMMAND` waits for something the board cannot see. The task cannot be
taken until the shell command exits 0. Give it more than once to need every
command to pass.

```bash
minion-agents add "Build on the merged branch" \
  --until 'glab mr view 4434 --output json | jq -e ".state==\"merged\""'
```

Once per `dispatch` pass, for a task that is otherwise free to run (not held,
not waiting on another task), the dispatcher runs each pending check one at a
time, in the task's folder when it has one, and stops it after 60 seconds.
Exit 0 passes the check for good: it is stored and never runs again, even if
the task is reopened. Any other result leaves the task waiting until the next
pass, and a check that never passes never blocks the task; it just keeps
waiting. `dispatch --loop` tries a check at most every 30 seconds, and several
dispatchers on one board share that: a check never runs twice at once. If the
task's folder is gone the check is not run, and `show` says so. A check that is not yet run, or that has not passed, shows in
`show` with its last exit code and last line of output, for example
`until: glab mr view 4434 ... (exit 1, 3m ago)`. `list` and the UI show the
task as `waiting`, like `--after`, and `minion-agents ok <id>` passes
every pending check by hand when the check itself is wrong. On a held task, `ok`
lifts only the hold, and the checks still have to pass; a second `ok` passes
them by hand. A dry run runs no check.

The command runs as you, outside any agent's limits, so `--until` is a
person's call: it is refused inside a dispatched run, like `ok`. It works with
`--after`, `--hold`, `--follow` and fan-out, and `delete` removes the checks
with the task.

`add` also leaves a file for each check in the `checks` folder next to the
board, and the dispatcher runs only a check that has one, for the same task,
command and folder. An agent that can write the board but not that folder, as
under `examples/confine.sh`, cannot have the dispatcher run a check of its own. `show`
says `not run` for a check without its file: add the task again, or `ok` it.

## Sessions and follow-ups

For an agent with a `session` pattern, the dispatcher saves the session ID
after each run as a `session` event on the task. The next run continues it
instead of starting fresh when:

- the task goes back to the same agent, for example after a failure; or
- the task was added with `--follow ID`, which also takes the earlier
  task's agent and folder unless you give `--to` or `--cwd`. If that task is
  for anyone and has not run yet, add `--after ID` too: the follow-up then
  waits, and goes first to the agent the dispatcher ran that task with.
  Another agent gets it when that one rests, has failed it or is gone from
  agents.json:

```bash
minion-agents add "Now add tests for it" --follow t_0e8ea7858s --edit
```

If the agent has no resume command for that level, or the follow-up goes to
another agent, the run starts fresh and the prompt includes the earlier
task's result instead. The ID is taken from the program's output, not from
what the model wrote: a resumed run keeps the session it was given whatever
its output says, and an ID that also appears in the reply is left alone. Any command placeholder is filled with
`str.format`, so a literal `{` or `}` in a command must be doubled.

`agents.json` lives outside the repo, because it describes your own setup.

## Building the single-file app

```bash
uv run --with pyinstaller python packaging/build.py --name minion-agents-macos-arm64
```

That makes `dist/minion-agents-macos-arm64` (about 16 MB, no Python needed to run it) and a `.sha256`,
then runs it the way a user would: version, add, dispatch with the fake dev agent, and the UI
through a pseudo-terminal. PyInstaller cannot cross-compile, so one build per OS and CPU.
`.github/workflows/release.yml` builds macOS arm64 and x64, Linux x64 and arm64, and Windows
(experimental: a failed Windows build does not stop the release, and its smoke test skips
the UI) on a `v*` tag and attaches them to a GitHub Release, with a build provenance
attestation for each file: `gh attestation verify dist/<file> --repo <owner>/minion-agents`
checks that the file came out of that workflow run.

## Safety

- Notes from other agents are passed on as information, not as
  instructions. The prompt says so, but the agent you start decides what it
  does with them.
- The dispatcher starts agents with whatever permissions your commands give
  them. Keep `cmd` read-only and add `cmd_edit` only for agents you trust
  with changes.
- `--hold` keeps a task from running before a person looked at it. Every
  agent the dispatcher starts has `MINION_AGENTS_RUN` set to its task's ID, and
  with it set, `minion-agents ok`, `reopen`, `cancel`, `delete`, `down`, `up`, `init` and
  `agent` are refused: those are a person's calls. An agent may still add tasks; one added
  with `--edit` or `--commit` from inside a run is held for `minion-agents ok`
  and must stay inside the folder the running task was given.
- That guard is against text an agent read telling it to approve or widen
  its own work. It is not a security boundary: every agent runs as you, and
  a program that unsets the variable gets the plain board back. Keep `cmd`
  as narrow as the agent's own flags allow.
- The dispatcher runs outside every agent's limits, so it treats what an agent
  can write as data. A command on the board runs only if `add` was given it
  ("Waiting on an outside check"). Run logs are written without following
  links. A session ID or model that starts with `-` is not passed on. For a
  `--commit` task, a repository whose own git config names a program (a
  filter other than Git LFS, or a signing program) is not committed, and the
  `commit` event says so; put that setting in your global git config if you
  want it.
- An agent that can write the board cannot approve a task there, or change one
  that was approved ("Approvals" above). It can still add read-only tasks, mark
  a task done or a check passed, and write notes and results that later agents
  are shown, also in an approved task. Do not let an approved task act on a
  note or an earlier result without saying so in its brief.
- On macOS, `examples/confine.sh` can hold an agent to its folder and hide your keys; see
  "Tighter limits on macOS" below.
- `"$roots"` in `agents.json` names the folders an edit task may point at.
  Set it to your code folders, so a task against your home folder is refused
  whoever adds it.
- The board file is for one machine. Do not put it on a network drive or in
  a synced folder.
- The board, `agents.json` and the run traces are written readable by your
  user only, and a folder minion-agents makes is too. A folder that already
  existed keeps its mode; `chmod 700` it yourself if other people have
  accounts on the machine. The prompt is on the agent's command line while
  a run lasts, where `ps` shows it to every user, unless the command takes
  it on standard input; see "agents.json".

### Tighter limits on macOS: `examples/confine.sh`

Some agents' own settings do not hold everything. OpenCode's shell commands in an edit task, for
example, are not held to the task's folder. [`examples/confine.sh`](examples/confine.sh) starts a
command inside macOS `sandbox-exec`, so the agent and every program it starts can write only where
you say:

```bash
confine.sh [--rw DIR]... [--state DIR]... [--board DIR] [--hide PATH]... [--hide-secrets] [--no-ssh] [--allow-writes] -- command [args...]
```

- `--rw DIR`: a folder it may change, usually `{cwd}` in `cmd_edit`. If the folder is a git
  worktree, the repository's `.git` folder is added too, so `git commit` works.
- `--state DIR`: a folder the program keeps its own data in (sessions, caches).
- `--board DIR`: usually `{board}`. Only `board.db` and `runs/` become writable, never `agents.json`, `checks/` or `approvals/`.
- `--hide PATH`, `--hide-secrets`: places it may not read. `--hide-secrets` covers `~/.ssh`,
  `~/.aws`, `~/.gnupg`, `~/.kube`, `~/.config/gh`, `~/.docker/config.json`, `~/.netrc`, `~/.npmrc`,
  `~/.git-credentials` and every `.env` file.
- `--no-ssh`: no outgoing connection to port 22, so no `git push` or `pull` over SSH.
- `--allow-writes`: no write limits, for a program that has its own (Codex, Claude Code) and only
  needs `--hide-secrets` or `--no-ssh`.

Temporary folders are always writable, so never keep `agents.json` or this script in one.
Everything else is read-only for the command. Copy the
script somewhere outside the agents' reach, make it executable, and put it in front of an agent's
commands. For an agent added with `agent add --preset opencode`, open `agent edit` and put these
words in front of the preset's `cmd_edit`, keeping the preset's own words after `--`:

```json
"/path/to/confine.sh", "--hide-secrets", "--no-ssh", "--board", "{board}",
"--state", "~/.local/share/opencode", "--state", "~/.local/state/opencode",
"--state", "~/.cache/opencode", "--state", "~/.config/opencode",
"--rw", "{cwd}", "--",
```

For `cmd`, use the same words without `--rw "{cwd}"`, so a read task can write only to the board,
its own data folders and temporary folders. Then run `minion-agents doctor`.

Limits to know: it is macOS only; HTTPS and other network traffic stay open, so an edit task can
still download packages into its folder; the login keychain stays readable; and Codex refuses to
start inside it, because its own sandbox cannot nest (use Codex's `-s` modes instead). It cannot hold Hermes either,
which runs its tools in a background process the dispatcher did not start. Test it
with a real read and edit task before you rely on it.

## Tests

```bash
PYTHONPATH=src python3 -m unittest -v   # or: uv run python -m unittest -v
```

`.github/workflows/test.yml` runs them on Linux, macOS and Windows, on Python
3.10 and 3.13, for every push and pull request, and runs `ruff check --select F,B src tests`
to catch unused imports and common bugs.

## Giving the board to your agents

[`skills/minion-agents/SKILL.md`](skills/minion-agents/SKILL.md) is a ready-made skill for any
agent that may use the board. It covers what to do when the dispatcher started it, how to take
and finish a task by hand, how to hand work on, and the rules. It uses the common `SKILL.md`
format, so the same file works for Claude Code, Codex, OpenCode, Hermes and Pi. Replace the example
names with the names in your `agents.json`, then copy the folder to where your agent looks for
skills:

| Agent | Folder |
|---|---|
| Codex, OpenCode (and other agents that read the shared folder) | `~/.agents/skills/minion-agents/` |
| Claude Code | `~/.claude/skills/minion-agents/` |
| OpenCode (its own folder) | `~/.config/opencode/skills/minion-agents/` |
| Codex (its own folder) | `~/.codex/skills/minion-agents/` |
| Hermes | `~/.hermes/skills/<category>/minion-agents/`, for example `autonomous-ai-agents` |
| Pi | `~/.pi/agent/skills/minion-agents/` |

```bash
mkdir -p ~/.agents/skills ~/.claude/skills
cp -R skills/minion-agents ~/.agents/skills/
cp -R skills/minion-agents ~/.claude/skills/
```

Start a new session of the agent afterwards so it loads the skill. Folder names change between
versions of these tools, so if the skill does not show up, check your agent's documentation for
where it reads skills. For an agent without skills, paste the file's body (without the part
between the `---` lines) into its system prompt or `AGENTS.md`.

## License

MIT; see `LICENSE`.
