import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from app.harness.persistence import SQLiteStore


_CRASH_DRIVER = """
import hashlib
import json
import os
from pathlib import Path
import sys
from uuid import uuid4
from unittest.mock import patch
from app.execution.backend import UnavailableBackend
from app.execution.gate import ExecutionGate
from app.harness.persistence import SQLiteStore
from app.policy.authorization import AuthorizationContext

workspace = Path(sys.argv[1])
point = sys.argv[3]
store = SQLiteStore(sys.argv[2], workspace=workspace)
context = AuthorizationContext('crash-test', str(uuid4()), str(workspace), capabilities=frozenset({'apply_patch'}))
gate = ExecutionGate(context, UnavailableBackend(), store=store)
proposal = gate.propose_patch({'changes': [{'path': 'module.py', 'base_sha256': hashlib.sha256((workspace / 'module.py').read_bytes()).hexdigest(), 'content': 'value = 2\\n'}]})
operation_id = proposal['operation_id']
gate.preview(operation_id, emit=lambda preview: None)
gate.confirm(operation_id)
print(json.dumps({'session_id': gate.approvals.session_id}), flush=True)
if point == 'approved':
    os._exit(23)
if point == 'intent':
    with patch('app.execution.gate.apply_prepared_patch', side_effect=lambda *args, **kwargs: os._exit(23)):
        gate.execute(operation_id)
if point == 'effect':
    transition = store.transition_operation
    def interrupted(session_id, operation, **kwargs):
        if operation['status'] == 'succeeded':
            os._exit(23)
        return transition(session_id, operation, **kwargs)
    with patch.object(store, 'transition_operation', side_effect=interrupted):
        gate.execute(operation_id)
gate.execute(operation_id)
os._exit(23)
"""


class PersistenceCrashTests(unittest.TestCase):
    def test_process_exit_preserves_intent_effect_and_receipt_boundaries(self):
        for point, expected_status, content, receipts in (
            ("approved", "approved", "value = 1\n", 0),
            ("intent", "executing", "value = 1\n", 0),
            ("effect", "executing", "value = 2\n", 0),
            ("receipt", "succeeded", "value = 2\n", 1),
        ):
            with self.subTest(point=point), tempfile.TemporaryDirectory() as directory:
                parent = Path(directory)
                workspace = parent / "workspace"
                workspace.mkdir()
                target = workspace / "module.py"
                target.write_text("value = 1\n", encoding="utf-8")
                state = parent / "state"
                completed = subprocess.run([sys.executable, "-S", "-B", "-c", _CRASH_DRIVER, str(workspace), str(state), point], cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=20)
                self.assertEqual(completed.returncode, 23, completed.stderr)
                session_id = json.loads(completed.stdout)["session_id"]
                with SQLiteStore(state, workspace=workspace) as reopened:
                    records = reopened.read_session(session_id)
                self.assertEqual(records["operations"][0]["status"], expected_status)
                self.assertEqual(len(records["receipts"]), receipts)
                self.assertEqual(target.read_text(encoding="utf-8"), content)


if __name__ == "__main__":
    unittest.main()
