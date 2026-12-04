# Source this to work on minion-agents without touching your real board, agents or log:
#
#     . dev/env.sh
#     minion-agents where                      # shows every file now points into .sandbox/
#     minion-agents add "try it" --to agent-a && minion-agents dispatch && minion-agents list --all
#
# It sets MINION_AGENTS_HOME to .sandbox/ in this repo (git ignores it) and writes an agents.json whose agents
# are dev/fake_agent.py, so dispatching costs nothing. Delete .sandbox/ to start over.
# Needs `minion-agents` on the PATH: `uv run minion-agents ...` works without installing, or run `uv tool install -e .`.
_dev_dir="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
export MINION_AGENTS_HOME="$(dirname "$_dev_dir")/.sandbox"
mkdir -p "$MINION_AGENTS_HOME"
if [ ! -f "$MINION_AGENTS_HOME/agents.json" ]; then
  python3 - "$_dev_dir/fake_agent.py" "$MINION_AGENTS_HOME/agents.json" <<'PY'
import json, sys
fake, out = sys.argv[1:]
def spec(name, parallel=1):
    cmd = [sys.executable, fake, "--name", name, "{prompt}"]
    return {"cmd": cmd, "cmd_edit": cmd[:2] + ["--edit"] + cmd[2:], "reply": "stdout", "parallel": parallel}
json.dump({"agent-a": spec("agent-a", 2), "agent-b": spec("agent-b")}, open(out, "w"), indent=2)
PY
fi
unset _dev_dir
echo "minion-agents sandbox: MINION_AGENTS_HOME=$MINION_AGENTS_HOME"
