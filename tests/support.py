"""Shared by the test files: a board in a throwaway folder, and fake agents that cost nothing to run."""
import sys
import tempfile
import unittest
from pathlib import Path
from minion_agents import db, dispatcher

PY = sys.executable


OK = {"cmd": [PY, "-c", "print('reply from a working agent')"]}


ECHO = {"cmd": [PY, "-c", "import sys; print(sys.argv[1])", "{prompt}"]}


LIMITED = {"cmd": [PY, "-c", "import sys; sys.exit(\"You've hit your usage limit. Try again at 5pm.\")"]}


BROKEN = {"cmd": [PY, "-c", "import sys; sys.exit('segfault in tool')"]}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = str(Path(self.tmp.name) / "board.db")
        self.conn = db.connect(self.db_path)
        self.addCleanup(self.conn.close)

    def status(self, task_id):
        return db.get(self.conn, task_id)["status"]

    def kinds(self, task_id):
        rows = self.conn.execute("SELECT agent, kind FROM events WHERE task_id = ? ORDER BY id", (task_id,))
        return [(r["agent"], r["kind"]) for r in rows]

    def dispatch(self, agents):
        dispatcher.dispatch(self.conn, agents=agents, timeout=30, say=lambda line: None)
