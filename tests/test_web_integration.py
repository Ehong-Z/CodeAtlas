from contextlib import redirect_stderr, redirect_stdout
import hashlib
from http.client import HTTPConnection
import io
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from app.cli.codeatlas import main as cli_main
from app.harness.persistence import SQLiteStore
from app.web.server import create_server
from app.web.tasks import TaskManager
from tests.test_coding_workflow import FixtureBackend


class WebIntegrationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.workspace = root / "workspace"
        self.workspace.mkdir()
        self.state = root / "state"
        self.target = self.workspace / "module.py"
        self.target.write_bytes(b"value = 1\n")
        self.server = None
        self.manager = None
        self.store = None
        self.backend = FixtureBackend([])
        self.addCleanup(self.stop)
        self.start()

    def start(self):
        self.store = SQLiteStore(self.state, workspace=self.workspace)
        self.manager = TaskManager(self.workspace, store=self.store, backend=self.backend)
        self.server = create_server(self.manager)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]
        self.origin = f"http://127.0.0.1:{self.port}"
        status, bootstrap = self.request("GET", "/api/bootstrap")
        self.assertEqual(status, 200)
        self.token = bootstrap["csrf_token"]

    def stop(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(timeout=2)
            self.assertFalse(self.thread.is_alive())
            self.server = None
        if self.manager is not None:
            self.manager.close()
            self.manager = None
        if self.store is not None:
            self.store.close()
            self.store = None

    def request(self, method, path, payload=None, *, headers=None, raw=False):
        connection = HTTPConnection("127.0.0.1", self.port, timeout=10)
        body = None
        outgoing = dict(headers or {})
        if method == "POST":
            body = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
            outgoing.update({"Origin": self.origin, "X-CodeAtlas-CSRF": self.token, "Content-Type": "application/json"})
        try:
            connection.request(method, path, body=body, headers=outgoing)
            response = connection.getresponse()
            content = response.read()
            return response.status, content.decode("utf-8") if raw else json.loads(content)
        finally:
            connection.close()

    def wait_for(self, task_id, *, approval=False):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            status, task = self.request("GET", f"/api/tasks/{task_id}")
            self.assertEqual(status, 200)
            reached = task["pending_approval"] is not None if approval else not task["active"]
            if reached:
                return task
            time.sleep(0.01)
        self.fail("HTTP任务未到达预期状态。")

    def create(self, payload=None):
        status, task = self.request("POST", "/api/tasks", payload or {"request_id": "demo", "prompt": "查看工作区", "mode": "demo"})
        self.assertEqual(status, 202, task)
        return task["task_id"]

    def propose(self):
        task_id = self.create({"request_id": "patch", "prompt": "修改module", "mode": "tool", "tool_name": "propose_patch", "arguments": {"changes": [{"path": "module.py", "base_sha256": hashlib.sha256(self.target.read_bytes()).hexdigest(), "content": "value = 2\n"}]}})
        detail = self.wait_for(task_id, approval=True)
        return task_id, {key: detail["pending_approval"][key] for key in ("operation_id", "snapshot_sha256")}

    def stream(self, task_id, *, after=-1, headers=None):
        status, content = self.request("GET", f"/api/tasks/{task_id}/events?after={after}", headers=headers, raw=True)
        self.assertEqual(status, 200)
        records = []
        for block in content.split("\n\n"):
            lines = block.splitlines()
            identifiers = [line.removeprefix("id: ") for line in lines if line.startswith("id: ")]
            data = [line.removeprefix("data: ") for line in lines if line.startswith("data: ")]
            if data:
                event = json.loads(data[0])
                self.assertEqual(int(identifiers[0]), event["sequence"])
                records.append(event)
        return records

    def test_demo_http_stream_and_cli_inspect_share_persistent_identity(self):
        with patch("app.web.tasks.OpenAICompatibleModel") as model:
            task_id = self.create()
            streamed = self.stream(task_id)
            detail = self.wait_for(task_id)
        model.assert_not_called()
        self.assertTrue(any(event["event_type"] == "model_delta" for event in streamed))
        self.assertTrue(any(event.get("tool_name") == "list_files" for event in streamed))
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors), patch("app.cli.codeatlas.configured_backend", return_value=self.backend):
            exit_code = cli_main(["--workspace", str(self.workspace), "--state-dir", str(self.state), "--inspect", task_id])
        self.assertEqual(exit_code, 0, errors.getvalue())
        inspected = json.loads(output.getvalue().splitlines()[-1])
        self.assertEqual(inspected["session"]["session_id"], task_id)
        self.assertEqual(inspected["session"]["status"], detail["status"])
        for key in ("event_id", "sequence"):
            self.assertEqual([event[key] for event in streamed], [event[key] for event in inspected["events"]])
        self.assertEqual(self.backend.calls, 0)

    def test_http_patch_approval_writes_once_but_report_requires_tests(self):
        task_id, approval = self.propose()
        status, waiting = self.request("GET", f"/api/tasks/{task_id}")
        self.assertEqual(status, 200)
        self.assertEqual(waiting["approval_status"], "pending")
        self.assertIn("+value = 2", waiting["pending_approval"]["diff"])
        self.assertEqual(self.target.read_bytes(), b"value = 1\n")
        status, accepted = self.request("POST", f"/api/tasks/{task_id}/approval", {**approval, "decision": "approve"})
        self.assertEqual(status, 202, accepted)
        final = self.wait_for(task_id)
        self.assertEqual(self.target.read_bytes(), b"value = 2\n")
        self.assertEqual(final["approval_status"], "approved")
        self.assertEqual(final["report_status"], "blocked")
        self.assertFalse(final["completion_report"]["is_complete"])
        status, rejected = self.request("POST", f"/api/tasks/{task_id}/approval", {**approval, "decision": "approve"})
        self.assertEqual(status, 409)
        self.assertEqual(rejected["error"]["code"], "approval_conflict")
        self.assertEqual(self.target.read_bytes(), b"value = 2\n")
        self.assertEqual(self.backend.calls, 0)

    def test_http_denial_and_duplicate_decision_never_write(self):
        task_id, approval = self.propose()
        before = self.store.read_session(task_id)
        for unused in range(2):
            self.request("GET", f"/api/tasks/{task_id}")
            self.request("GET", f"/api/sessions/{task_id}")
        self.assertEqual(self.store.read_session(task_id), before)
        status, denied = self.request("POST", f"/api/tasks/{task_id}/approval", {**approval, "decision": "deny"})
        self.assertEqual(status, 202, denied)
        final = self.wait_for(task_id)
        self.assertEqual((final["status"], final["approval_status"]), ("denied", "denied"))
        status, duplicate = self.request("POST", f"/api/tasks/{task_id}/approval", {**approval, "decision": "approve"})
        self.assertEqual(status, 409)
        self.assertEqual(duplicate["error"]["code"], "approval_conflict")
        self.assertEqual(self.target.read_bytes(), b"value = 1\n")

    def test_refresh_and_sse_reconnect_do_not_append_or_replay(self):
        task_id = self.create()
        self.wait_for(task_id)
        before = self.store.read_session(task_id)
        events = self.stream(task_id)
        cursor = events[len(events) // 2]["sequence"]
        resumed = self.stream(task_id, headers={"Last-Event-ID": str(cursor)})
        self.assertEqual([event["event_id"] for event in resumed], [event["event_id"] for event in events if event["sequence"] > cursor])
        self.assertEqual(self.stream(task_id, after=events[-1]["sequence"]), [])
        for path in ("/api/tasks", "/api/sessions", f"/api/tasks/{task_id}", f"/api/sessions/{task_id}"):
            status, response = self.request("GET", path)
            self.assertEqual(status, 200, response)
        self.assertEqual(self.store.read_session(task_id), before)
        self.assertEqual(self.target.read_bytes(), b"value = 1\n")

    def test_restart_restores_history_identity_and_http_idempotency(self):
        payload = {"request_id": "durable", "prompt": "查看文件", "mode": "demo"}
        task_id = self.create(payload)
        before = self.wait_for(task_id)
        self.stop()
        self.start()
        status, restored = self.request("GET", f"/api/tasks/{task_id}")
        self.assertEqual(status, 200)
        self.assertEqual(restored["messages"], before["messages"])
        self.assertEqual([event["event_id"] for event in restored["events"]], [event["event_id"] for event in before["events"]])
        self.assertEqual([(event["type"], event["event_type"]) for event in restored["events"]], [(event["type"], event["event_type"]) for event in before["events"]])
        self.assertEqual(self.create(payload), task_id)
        status, recovery = self.request("POST", f"/api/tasks/{task_id}/recover")
        self.assertEqual(status, 200)
        self.assertFalse(recovery["replayed"])
        self.assertEqual(recovery["workspace_check"], "unchanged")
        status, conflict = self.request("POST", "/api/tasks", {**payload, "prompt": "另一个请求"})
        self.assertEqual(status, 409)
        self.assertEqual(conflict["error"]["code"], "idempotency_conflict")
        status, continuation = self.request("POST", f"/api/tasks/{task_id}/messages", {"request_id": "continue", "prompt": "继续查看", "mode": "demo"})
        self.assertEqual(status, 202, continuation)
        final = self.wait_for(task_id)
        self.assertGreater(len(final["messages"]), len(restored["messages"]))
        self.assertEqual(self.target.read_bytes(), b"value = 1\n")


if __name__ == "__main__":
    unittest.main()
