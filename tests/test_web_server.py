import contextlib
from http.client import HTTPConnection, HTTPResponse
import io
import json
from pathlib import Path
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch

from app.web.server import MAX_BODY_BYTES, create_server


class ManagerFailure(Exception):
    def __init__(self, code, status_code):
        super().__init__("private-manager-error-sentinel")
        self.code = code
        self.status_code = status_code


class ManagerDouble:
    def __init__(self):
        self.calls = []
        self.event_queries = []
        self.records = []
        self.task = {"task_id": "task-1", "session_id": "session-1", "mode": "demo",
                     "status": "completed", "report_status": "ready", "approval_status": "none",
                     "run_id": "run-1", "active": False, "error_code": None}

    def bootstrap(self):
        return {"workspace": "workspace", "tools": [], "model_configured": False}

    def list_tasks(self):
        return [self.task]

    def create_task(self, payload):
        self.calls.append(("create", payload))
        return self.task

    def get_task(self, task_id):
        if task_id != "task-1":
            raise ManagerFailure("task_not_found", 404)
        return {**self.task, "messages": [], "events": self.records,
                "pending_approval": None, "completion_report": None}

    def events(self, task_id, after=-1):
        self.get_task(task_id)
        self.event_queries.append(after)
        return [record for record in self.records if record["sequence"] > after]

    def continue_task(self, task_id, payload):
        self.get_task(task_id)
        self.calls.append(("messages", task_id, payload))
        return self.task

    def approve(self, task_id, payload):
        self.get_task(task_id)
        self.calls.append(("approval", task_id, payload))
        return self.task

    def cancel(self, task_id):
        self.get_task(task_id)
        self.calls.append(("cancel", task_id))
        return self.task

    def recover(self, task_id):
        self.get_task(task_id)
        self.calls.append(("recover", task_id))
        return self.task

    def reconcile(self, task_id, payload):
        self.get_task(task_id)
        self.calls.append(("reconcile", task_id, payload))
        return self.task

    def list_sessions(self):
        return [{"session_id": "session-1"}]

    def inspect_session(self, session_id):
        if session_id != "session-1":
            raise ManagerFailure("session_not_found", 404)
        return {"session_id": session_id, "events": self.records}


def event(sequence):
    return {"schema": "codeatlas-cli/v1", "sequence": sequence,
            "event_id": f"event-{sequence}", "type": "model_delta",
            "session_id": "session-1", "text": f"delta {sequence}"}


class WebServerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.static = self.root / "dist"
        self.static.mkdir()
        (self.static / "index.html").write_text("<html>console-fixture</html>", encoding="utf-8")
        (self.static / "assets").mkdir()
        (self.static / "assets" / "app.js").write_text("console.log('asset-fixture')", encoding="utf-8")
        for target in (self.root / ".env", self.static / ".env", self.static / "assets" / ".env"):
            target.write_text("SECRET=private-secret-sentinel", encoding="utf-8")
        self.manager = ManagerDouble()
        self.server = create_server(self.manager, static_directory=self.static)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.port = self.server.server_address[1]
        self.origin = f"http://127.0.0.1:{self.port}"
        status, _, body = self.request("GET", "/api/bootstrap")
        self.assertEqual(status, 200)
        self.token = json.loads(body)["csrf_token"]

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.assertFalse(self.thread.is_alive())

    def request(self, method, path, *, body=None, headers=None):
        connection = HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def raw_request(self, method, path, headers, body=b""):
        request = f"{method} {path} HTTP/1.1\r\n".encode("ascii")
        request += b"".join(f"{name}: {value}\r\n".encode("latin-1") for name, value in headers)
        with socket.create_connection(("127.0.0.1", self.port), timeout=3) as connection:
            connection.sendall(request + b"\r\n" + body)
            response = HTTPResponse(connection)
            response.begin()
            return response.status, dict(response.getheaders()), response.read()

    def post_headers(self):
        return {"Origin": self.origin, "X-CodeAtlas-CSRF": self.token,
                "Content-Type": "application/json"}

    def post(self, path="/api/tasks", payload=None, *, headers=None):
        if payload is None:
            payload = {"request_id": "request-1", "prompt": "hello", "mode": "demo"}
        return self.request("POST", path, body=json.dumps(payload).encode("utf-8"),
                            headers=self.post_headers() if headers is None else headers)

    def assert_error(self, result, status, code=None):
        actual_status, headers, body = result
        self.assertEqual(actual_status, status, body)
        self.assertTrue(headers["Content-Type"].startswith("application/json"))
        payload = json.loads(body)
        self.assertIsInstance(payload["error"]["code"], str)
        self.assertIsInstance(payload["error"]["message"], str)
        if code is not None:
            self.assertEqual(payload["error"]["code"], code)
        self.assertNotIn(b"private-manager-error", body)

    def sse(self, path, *, headers=None):
        status, response_headers, body = self.request("GET", path, headers=headers)
        self.assertEqual(status, 200, body)
        self.assertTrue(response_headers["Content-Type"].startswith("text/event-stream"))
        events = []
        for block in body.decode("utf-8").split("\n\n"):
            lines = block.splitlines()
            identifiers = [line[4:] for line in lines if line.startswith("id: ")]
            data = [line[6:] for line in lines if line.startswith("data: ")]
            if data:
                self.assertEqual(len(identifiers), 1)
                events.append((int(identifiers[0]), json.loads("\n".join(data))))
        return events

    def test_bootstrap_token_creates_one_task(self):
        self.assertGreaterEqual(len(self.token), 32)
        payload = {"request_id": "request-1", "prompt": "你好", "mode": "demo"}
        status, _, body = self.post(payload=payload)
        self.assertEqual(status, 202)
        self.assertEqual(json.loads(body)["task_id"], "task-1")
        self.assertEqual(self.manager.calls, [("create", payload)])

    def test_responses_have_no_store_and_browser_security_headers(self):
        for path in ("/api/bootstrap", "/api/tasks", "/missing", "/", "/assets/app.js"):
            with self.subTest(path=path):
                _, headers, _ = self.request("GET", path)
                self.assertEqual(headers["Cache-Control"], "no-store")
                self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
                self.assertEqual(headers["X-Frame-Options"], "DENY")
                self.assertEqual(headers["Cross-Origin-Resource-Policy"], "same-origin")
                self.assertEqual(headers["Referrer-Policy"], "no-referrer")
                self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
                self.assertNotIn("Access-Control-Allow-Origin", headers)

    def test_missing_wrong_and_duplicate_csrf_tokens_are_rejected(self):
        for token in (None, "wrong-token", "é"):
            with self.subTest(token=token):
                headers = self.post_headers()
                if token is None:
                    del headers["X-CodeAtlas-CSRF"]
                else:
                    headers["X-CodeAtlas-CSRF"] = token
                self.assert_error(self.post(headers=headers), 403, "invalid_csrf")
        headers = [("Host", f"127.0.0.1:{self.port}"), *self.post_headers().items(),
                   ("X-CodeAtlas-CSRF", self.token), ("Content-Length", "2")]
        self.assert_error(self.raw_request("POST", "/api/tasks", headers, b"{}"), 403, "invalid_csrf")
        self.assertEqual(self.manager.calls, [])

    def test_posts_require_explicit_exact_allowed_origin(self):
        for origin in (None, "null", "https://attacker.example", self.origin + ".attacker.example", self.origin + "/", "http://127.0.0.1:1"):
            with self.subTest(origin=origin):
                headers = self.post_headers()
                if origin is None:
                    del headers["Origin"]
                else:
                    headers["Origin"] = origin
                self.assert_error(self.post(headers=headers), 403, "invalid_origin")
        self.assertEqual(self.manager.calls, [])

    def test_cross_origin_reads_cannot_obtain_token_or_events(self):
        for path in ("/api/bootstrap", "/api/tasks", "/api/tasks/task-1/events"):
            for headers in ({"Origin": "https://attacker.example"}, {"Sec-Fetch-Site": "cross-site"}):
                with self.subTest(path=path, headers=headers):
                    result = self.request("GET", path, headers=headers)
                    self.assert_error(result, 403, "invalid_origin")
                    self.assertNotIn(self.token.encode(), result[2])
        self.assertEqual(self.manager.event_queries, [])

    def test_bad_and_duplicate_hosts_are_rejected(self):
        for host in ("attacker.example", f"attacker.example:{self.port}", "127.0.0.1", "127.0.0.1:1", f"127.0.0.1:{self.port}@attacker.example"):
            with self.subTest(host=host):
                self.assert_error(self.request("GET", "/api/bootstrap", headers={"Host": host}), 403, "invalid_host")
        for hosts in ([], [("Host", f"127.0.0.1:{self.port}"), ("Host", f"localhost:{self.port}")]):
            self.assert_error(self.raw_request("GET", "/api/bootstrap", hosts), 403, "invalid_host")

    def test_duplicate_origins_are_rejected(self):
        headers = [("Host", f"127.0.0.1:{self.port}"), ("Origin", self.origin), ("Origin", self.origin)]
        self.assert_error(self.raw_request("GET", "/api/bootstrap", headers), 403, "invalid_origin")

    def test_json_content_type_is_required(self):
        for content_type in (None, "text/plain", "application/x-www-form-urlencoded"):
            with self.subTest(content_type=content_type):
                headers = self.post_headers()
                if content_type is None:
                    del headers["Content-Type"]
                else:
                    headers["Content-Type"] = content_type
                self.assert_error(self.post(headers=headers), 415, "invalid_content_type")
        self.assertEqual(self.manager.calls, [])

    def test_unknown_fields_cannot_select_workspace_or_credentials(self):
        actions = {"/api/tasks": {"workspace": "elsewhere"},
                   "/api/tasks/task-1/messages": {"model_api_key": "secret"},
                   "/api/tasks/task-1/approval": {"command": "arbitrary"},
                   "/api/tasks/task-1/cancel": {"force": True},
                   "/api/tasks/task-1/recover": {"execute": True},
                   "/api/tasks/task-1/reconcile": {"workspace": "elsewhere"}}
        for path, payload in actions.items():
            with self.subTest(path=path):
                self.assert_error(self.post(path, payload), 400, "invalid_arguments")
        self.assertEqual(self.manager.calls, [])

    def test_invalid_json_duplicate_fields_and_nonfinite_numbers_are_rejected(self):
        for body in (b"[]", b"null", b"not-json", b'{"mode":"demo","mode":"model"}',
                     b'{"arguments":{"value":NaN}}', b'{"arguments":{"value":Infinity}}',
                     b'{"arguments":{"value":1e999}}', b'{"arguments":{"value":-1e999}}', b'"\xff"'):
            with self.subTest(body=body):
                self.assert_error(self.request("POST", "/api/tasks", body=body, headers=self.post_headers()), 400, "invalid_json")
        self.assertEqual(self.manager.calls, [])

    def test_oversized_body_is_rejected_before_reading(self):
        headers = [("Host", f"127.0.0.1:{self.port}"), *self.post_headers().items(),
                   ("Content-Length", str(MAX_BODY_BYTES + 1))]
        self.assert_error(self.raw_request("POST", "/api/tasks", headers), 413, "body_too_large")
        self.assertEqual(self.manager.calls, [])

    def test_chunked_and_ambiguous_lengths_are_rejected(self):
        base = [("Host", f"127.0.0.1:{self.port}"), *self.post_headers().items()]
        cases = [([("Transfer-Encoding", "chunked")], 400),
                 ([("Content-Length", "2"), ("Transfer-Encoding", "chunked")], 400),
                 ([("Content-Length", "2"), ("Content-Length", "2")], 411),
                 ([("Content-Length", "-1")], 411),
                 ([("Content-Length", "2,2")], 411), ([], 411)]
        for framing, status in cases:
            with self.subTest(framing=framing):
                self.assert_error(self.raw_request("POST", "/api/tasks", base + framing, b"{}"), status, "invalid_body")
        self.assertEqual(self.manager.calls, [])

    def test_get_and_head_never_trigger_mutation_routes(self):
        for method in ("GET", "HEAD"):
            for action in ("messages", "approval", "cancel", "recover", "reconcile"):
                with self.subTest(method=method, action=action):
                    self.assertEqual(self.request(method, f"/api/tasks/task-1/{action}")[0], 404)
        self.assertEqual(self.manager.calls, [])

    def test_read_routes_return_shared_records_without_mutation(self):
        expectations = {"/api/tasks": "tasks", "/api/tasks/task-1": "task_id",
                        "/api/sessions": "sessions", "/api/sessions/session-1": "session_id"}
        for path, field in expectations.items():
            with self.subTest(path=path):
                status, _, body = self.request("GET", path)
                self.assertEqual(status, 200)
                self.assertIn(field, json.loads(body))
        self.assertEqual(self.manager.calls, [])

    def test_explicit_actions_delegate_only_expected_payload(self):
        actions = [("messages", {"request_id": "next-1", "prompt": "continue"}, 202),
                   ("approval", {"operation_id": "op-1", "snapshot_sha256": "a" * 64, "decision": "deny"}, 202),
                   ("cancel", {}, 200), ("recover", {}, 200),
                   ("reconcile", {"session_id": "session-1", "operation_id": "op-1"}, 200)]
        for action, payload, status in actions:
            with self.subTest(action=action):
                self.assertEqual(self.post(f"/api/tasks/task-1/{action}", payload)[0], status)
                expected = (action, "task-1") if action in {"cancel", "recover"} else (action, "task-1", payload)
                self.assertEqual(self.manager.calls[-1], expected)
        self.assertEqual(len(self.manager.calls), len(actions))

    def test_missing_tasks_and_sessions_have_stable_404(self):
        for path, code in (("/api/tasks/missing", "task_not_found"),
                           ("/api/tasks/missing/events", "task_not_found"),
                           ("/api/sessions/missing", "session_not_found")):
            with self.subTest(path=path):
                self.assert_error(self.request("GET", path), 404, code)
        self.assert_error(self.post("/api/tasks/missing/cancel", {}), 404, "task_not_found")
        self.assertEqual(self.manager.calls, [])

    def test_manager_errors_are_redacted_and_do_not_reach_logs(self):
        for failure, status, code in ((RuntimeError("private-manager-error-sentinel api_key=secret"), 500, "internal_error"),
                                      (ManagerFailure("workspace_changed", 409), 409, "workspace_changed")):
            with self.subTest(code=code), patch.object(self.manager, "create_task", side_effect=failure):
                output = io.StringIO()
                with contextlib.redirect_stderr(output), contextlib.redirect_stdout(output):
                    result = self.post()
                self.assert_error(result, status, code)
                self.assertNotIn("private-manager-error", output.getvalue())
                self.assertNotIn(b"api_key=secret", result[2])

    def test_sse_orders_deduplicates_and_reconnects_without_mutations(self):
        self.manager.records = [event(2), event(0), event(1), event(1)]
        first = self.sse("/api/tasks/task-1/events?after=-1")
        self.assertEqual([sequence for sequence, _ in first], [0, 1, 2])
        self.manager.records.append(event(3))
        resumed = self.sse("/api/tasks/task-1/events?after=0", headers={"Last-Event-ID": "2"})
        self.assertEqual([sequence for sequence, _ in resumed], [3])
        self.assertEqual(self.sse("/api/tasks/task-1/events", headers={"Last-Event-ID": "3"}), [])
        for sequence, record in first + resumed:
            self.assertEqual(sequence, record["sequence"])
            self.assertEqual(record["event_id"], f"event-{sequence}")
            self.assertEqual(record["schema"], "codeatlas-cli/v1")
        self.assertEqual(self.manager.calls, [])

    def test_sse_uses_later_query_cursor_and_rejects_invalid_cursors(self):
        self.manager.records = [event(0), event(1), event(2)]
        self.assertEqual([sequence for sequence, _ in self.sse("/api/tasks/task-1/events?after=1", headers={"Last-Event-ID": "0"})], [2])
        for query in ("after=-2", "after=abc", "after=1&after=2", "after=", "after=9223372036854775808", "replay=true"):
            with self.subTest(query=query):
                self.assert_error(self.request("GET", f"/api/tasks/task-1/events?{query}"), 400, "invalid_cursor")
        self.assert_error(self.request("GET", "/api/tasks/task-1/events", headers={"Last-Event-ID": "not-an-id"}), 400, "invalid_cursor")
        self.assertEqual(self.manager.calls, [])

    def test_live_sse_disconnect_reconnect_only_delivers_unseen_events(self):
        self.manager.task["active"] = True
        self.manager.records = [event(0)]
        connection = HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            connection.request("GET", "/api/tasks/task-1/events")
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            first = []
            for _ in range(8):
                line = response.readline()
                first.append(line)
                if line.startswith(b"data: "):
                    break
            self.assertIn(b"id: 0\n", first)
            self.assertTrue(any(line.startswith(b"data: ") for line in first))
            response.close()
        finally:
            connection.close()
            self.manager.task["active"] = False
        self.manager.records.append(event(1))
        resumed = self.sse("/api/tasks/task-1/events", headers={"Last-Event-ID": "0"})
        self.assertEqual([sequence for sequence, _ in resumed], [1])
        self.assertEqual(self.manager.calls, [])

    def test_sse_failure_after_headers_cannot_append_http_error_or_secret(self):
        with patch.object(self.manager, "events", side_effect=RuntimeError("private-manager-error-sentinel")):
            status, headers, body = self.request("GET", "/api/tasks/task-1/events")
        self.assertEqual(status, 200)
        self.assertTrue(headers["Content-Type"].startswith("text/event-stream"))
        self.assertNotIn(b"HTTP/1.1", body)
        self.assertNotIn(b"private-manager-error", body)
        self.assertEqual(self.manager.calls, [])

    def test_concurrent_stream_budget_rejects_excess_connections(self):
        self.manager.task["active"] = True
        connections = []
        responses = []
        try:
            for _ in range(32):
                connection = HTTPConnection("127.0.0.1", self.port, timeout=3)
                connections.append(connection)
                connection.request("GET", "/api/tasks/task-1/events")
                response = connection.getresponse()
                responses.append(response)
                self.assertEqual(response.status, 200)
            for method, body in (("GET", None), ("GET", None), ("POST", b"{}")):
                with self.subTest(method=method):
                    status, headers, _ = self.request(method, "/api/bootstrap", body=body)
                    self.assertEqual(status, 503)
                    self.assertEqual(headers.get("Cache-Control"), "no-store")
                    self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        finally:
            self.manager.task["active"] = False
            for response in responses:
                response.close()
            for connection in connections:
                connection.close()
        self.assertEqual(self.manager.calls, [])

    def test_oversized_request_line_and_header_count_have_safe_errors(self):
        result = self.request("GET", "/" + "a" * 66000)
        self.assert_error(result, 414)
        self.assertEqual(result[1].get("Cache-Control"), "no-store")
        headers = [("Host", f"127.0.0.1:{self.port}")]
        headers.extend((f"X-Fixture-{index}", "value") for index in range(101))
        result = self.raw_request("GET", "/api/bootstrap", headers)
        self.assert_error(result, 431)
        self.assertEqual(result[1].get("Cache-Control"), "no-store")
        self.assertEqual(self.manager.calls, [])

    def test_incomplete_body_is_rejected_without_mutation(self):
        headers = [("Host", f"127.0.0.1:{self.port}"), *self.post_headers().items(),
                   ("Content-Length", "100")]
        request = b"POST /api/tasks HTTP/1.1\r\n"
        request += b"".join(f"{name}: {value}\r\n".encode("ascii") for name, value in headers)
        with socket.create_connection(("127.0.0.1", self.port), timeout=3) as connection:
            connection.sendall(request + b"\r\n{}")
            connection.shutdown(socket.SHUT_WR)
            response = HTTPResponse(connection)
            response.begin()
            self.assert_error((response.status, dict(response.getheaders()), response.read()), 400, "invalid_json")
        self.assertEqual(self.manager.calls, [])

    def test_only_index_and_assets_are_served(self):
        for path, expected in (("/", b"console-fixture"), ("/index.html", b"console-fixture"), ("/assets/app.js", b"asset-fixture")):
            with self.subTest(path=path):
                status, _, body = self.request("GET", path)
                self.assertEqual(status, 200)
                self.assertIn(expected, body)
        (self.static / "private.txt").write_text("private-root-sentinel", encoding="utf-8")
        self.assert_error(self.request("GET", "/private.txt"), 404)

    def test_design_preview_serves_frontend_without_calling_manager(self):
        for method in ("GET", "HEAD"):
            for path in ("/?preview=1", "/index.html?preview=1"):
                with self.subTest(method=method, path=path):
                    status, headers, body = self.request(method, path)
                    self.assertEqual(status, 200)
                    self.assertTrue(headers["Content-Type"].startswith("text/html"))
                    self.assertEqual(body, b"" if method == "HEAD" else b"<html>console-fixture</html>")
        self.assertEqual(self.manager.calls, [])

    def test_design_preview_rejects_unsupported_query_parameters(self):
        for path in ("/?preview=0", "/?preview=1&preview=1", "/?preview=1&extra=1", "/assets/app.js?preview=1", "/?other=1"):
            with self.subTest(path=path):
                self.assert_error(self.request("GET", path), 404)

    def test_static_traversal_dotfiles_and_windows_paths_never_leak_secrets(self):
        paths = ("/.env", "/assets/.env", "/../.env", "/assets/../../.env",
                 "/assets/%2e%2e/%2e%2e/.env", "/assets/%252e%252e/.env",
                 "/assets/%5c..%5c.env", "/assets/..\\.env", "/assets/C:/.env",
                 "/assets/app.js:secret", "/assets/app.js%00", "/assets//.env")
        for path in paths:
            with self.subTest(path=path):
                status, _, body = self.request("GET", path)
                self.assertIn(status, (400, 404))
                self.assertNotIn(b"secret-sentinel", body)

    def test_static_symlink_does_not_expose_external_file(self):
        outside = self.root / "outside.js"
        outside.write_text("external-file-secret-sentinel", encoding="utf-8")
        target = self.static / "assets" / "linked.js"
        try:
            target.symlink_to(outside)
        except OSError:
            self.skipTest("Windows does not grant symlink creation to this test process")
        result = self.request("GET", "/assets/linked.js")
        self.assert_error(result, 404)
        self.assertNotIn(b"external-file-secret-sentinel", result[2])

    def test_symlink_and_junction_checks_are_enforced_without_host_privileges(self):
        for attribute in ("is_symlink", "is_junction"):
            with self.subTest(attribute=attribute), patch.object(Path, attribute, return_value=True):
                self.assert_error(self.request("GET", "/assets/app.js"), 404)

    def test_non_loopback_bindings_and_invalid_ports_are_rejected(self):
        for host in ("0.0.0.0", "::", "::1", "localhost", "192.0.2.1", "127.0.0.2"):
            with self.subTest(host=host), self.assertRaises(ValueError):
                create_server(self.manager, host=host)
        for port in (-1, 65536, True, "8000"):
            with self.subTest(port=port), self.assertRaises(ValueError):
                create_server(self.manager, port=port)

    def test_development_origins_must_be_explicit_loopback_http(self):
        for origin in ("https://attacker.example", "http://0.0.0.0:5173", "http://127.0.0.1", "http://127.0.0.1:5173/", "http://user@127.0.0.1:5173", "http://127.0.0.1:5173?query=1"):
            with self.subTest(origin=origin), self.assertRaises(ValueError):
                create_server(self.manager, dev_origin=origin)

    def test_unsupported_methods_have_safe_json_and_no_store(self):
        for method in ("OPTIONS", "PUT", "DELETE", "PATCH", "TRACE"):
            with self.subTest(method=method):
                status, headers, body = self.request(method, "/api/tasks")
                self.assertIn(status, (405, 501))
                self.assertEqual(headers.get("Cache-Control"), "no-store")
                self.assertTrue(headers.get("Content-Type", "").startswith("application/json"), body)
        self.assertEqual(self.manager.calls, [])


if __name__ == "__main__":
    unittest.main()
