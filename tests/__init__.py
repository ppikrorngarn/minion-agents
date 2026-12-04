"""Every test runs against a throwaway MINION_AGENTS_HOME, so none can touch a real board or agents.json."""
import atexit
import os
import tempfile

for var in ("MINION_AGENTS_DB", "MINION_AGENTS_AGENTS", "MINION_AGENTS_LOG"):
    os.environ.pop(var, None)
_home = tempfile.TemporaryDirectory(prefix="minion-agents-test-home-")
atexit.register(_home.cleanup)
os.environ["MINION_AGENTS_HOME"] = _home.name
