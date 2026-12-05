from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from app.tui.inspection import InspectionService, python_import_graph


class _Store:
    def __init__(self, workspace):
        self.workspace = str(workspace)
        self.calls = []

    def list_sessions(self):
        self.calls.append("list_sessions")
        return [{"session_id": str(index), "workspace": self.workspace, "status": "awaiting_approval"} for index in range(3)]

    def read_session(self, session_id):
        self.calls.append(("read_session", session_id))
        return {"session": {"session_id": session_id, "workspace": self.workspace, "status": "awaiting_approval"}, "events": [{"type": "operation_approved", "text": "x" * 50} for _ in range(5)], "operations": [{"status": "approved"}]}

    def list_sessions_page(self, *, limit):
        sessions = self.list_sessions()
        return {"sessions": sessions[:limit], "truncated": len(sessions) > limit}

    def read_session_page(self, session_id, *, max_events, max_records):
        records = self.read_session(session_id)
        records["events"] = records["events"][-max_events:]
        records["truncated"] = max_events < 5
        return records


class _Backend:
    def __init__(self):
        self.checks = 0

    def identity(self):
        return {"name": "fixture", "isolation": True}

    def check(self):
        self.checks += 1
        return {"status": "ready", "cleanup_confirmed": True}


class InspectionTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="codeatlas-tui-inspection-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name).resolve()
        self.service = InspectionService(self.root)

    def test_directory_is_lazy_and_file_preview_obeys_policy(self):
        (self.root / "nested").mkdir()
        (self.root / "nested" / "ordinary.txt").write_text("first\nsecond\nthird\n", encoding="utf-8")
        (self.root / ".env").write_text("private body", encoding="utf-8")
        listing = self.service.directory()
        self.assertEqual([entry["path"] for entry in listing["entries"]], ["nested"])
        preview = self.service.file("nested/ordinary.txt", start_line=2, max_lines=1)
        self.assertEqual(preview["content"], "second")
        self.assertTrue(preview["truncated"])
        self.assertEqual(self.service.file(".env")["error"]["code"], "sensitive_path")
        self.assertEqual(self.service.directory("../outside")["status"], "denied")
        self.assertEqual(self.service.file("nested/ordinary.txt")["source"], "workspace_file")

    def test_sessions_browse_only_list_and_read_never_resume(self):
        store = _Store(self.root)
        service = InspectionService(self.root, store=store)
        listing = service.sessions(limit=2)
        self.assertTrue(listing["truncated"])
        self.assertEqual(len(listing["sessions"]), 2)
        detail = service.session("1", max_events=2, max_text_chars=10)
        self.assertEqual(detail["operations"][0]["status"], "approved")
        self.assertEqual(len(detail["events"]), 2)
        self.assertTrue(detail["read_only"])
        self.assertTrue(detail["truncated"])
        self.assertEqual(store.calls, ["list_sessions", ("read_session", "1")])

    def test_session_workspace_mismatch_and_missing_store_are_honest(self):
        self.assertEqual(self.service.sessions()["status"], "unavailable")
        store = _Store(self.root / "other")
        service = InspectionService(self.root, store=store)
        self.assertEqual(service.sessions()["sessions"], [])
        self.assertEqual(service.session("1")["error"]["code"], "session_workspace_mismatch")
        self.assertEqual(service.sessions(limit=0)["status"], "denied")

    def test_backend_check_only_runs_on_explicit_check(self):
        backend = _Backend()
        service = InspectionService(self.root, backend=backend)
        self.assertEqual(service.backend_status()["status"], "unchecked")
        self.assertEqual(backend.checks, 0)
        checked = service.backend_status(check=True)
        self.assertEqual(checked["status"], "ready")
        self.assertTrue(checked["checked"])
        self.assertEqual(backend.checks, 1)
        self.assertEqual(service.backend_status()["observed_at"], checked["observed_at"])
        self.assertEqual(backend.checks, 1)

    def test_static_import_graph_cycles_relative_imports_and_no_execution(self):
        package = self.root / "pkg"
        package.mkdir()
        (package / "__init__.py").write_text("from . import a\n", encoding="utf-8")
        (package / "a.py").write_text("from . import b\nimport os\nraise RuntimeError('must never execute')\n", encoding="utf-8")
        (package / "b.py").write_text("from .a import Example\n", encoding="utf-8")
        (self.root / "broken.py").write_text("def invalid(:\n", encoding="utf-8")
        (self.root / ".env.py").write_text("private import body", encoding="utf-8")
        result = self.service.import_graph()
        self.assertEqual(result["status"], "ok")
        self.assertTrue(result["static_only"])
        self.assertIn(["pkg/a.py", "pkg/b.py"], result["cycles"])
        self.assertTrue(any(edge["target"] == "external:os" for edge in result["edges"]))
        self.assertTrue(any(error["code"] == "invalid_python_syntax" for error in result["errors"]))
        self.assertFalse(any(node["path"].startswith(".env") for node in result["nodes"]))

    def test_graph_budget_skips_oversized_files_and_sensitive_links(self):
        (self.root / "large.py").write_text("import os\n" * 100, encoding="utf-8")
        (self.root / "small.py").write_text("import sys\n", encoding="utf-8")
        (self.root / ".venv").mkdir()
        (self.root / ".venv" / "private.py").write_text("import private\n", encoding="utf-8")
        result = self.service.import_graph(max_file_bytes=50)
        self.assertTrue(result["truncated"])
        self.assertTrue(any(error["code"] == "file_budget_exhausted" for error in result["errors"]))
        self.assertFalse(any(node["path"].startswith(".venv") for node in result["nodes"]))
        self.assertEqual(self.service.import_graph("../outside")["status"], "denied")
        self.assertEqual(self.service.import_graph(max_files=True)["status"], "denied")
        self.assertTrue(self.service.import_graph(max_files=1)["truncated"])

    def test_graph_and_preview_reject_symlinks(self):
        target = self.root / "ordinary.py"
        target.write_text("import os\n", encoding="utf-8")
        link = self.root / "linked.py"
        try:
            link.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("Symlink creation is unavailable")
        self.assertEqual(self.service.file("linked.py")["status"], "denied")
        self.assertEqual(self.service.import_graph("linked.py")["error"]["code"], "reparse_point")
        self.assertFalse(any(node["path"] == "linked.py" for node in self.service.import_graph()["nodes"]))

    def test_cancelled_service_does_not_read_store_or_check_backend(self):
        store, backend = _Store(self.root), _Backend()
        service = InspectionService(self.root, store=store, backend=backend, cancelled=lambda: True)
        for action in (service.directory, lambda: service.file("ordinary.py"), service.sessions, lambda: service.session("1"), service.import_graph, lambda: service.backend_status(check=True)):
            self.assertEqual(action()["status"], "cancelled")
        self.assertEqual(store.calls, [])
        self.assertEqual(backend.checks, 0)

    def test_service_forwards_cancellation_to_git_operations(self):
        def callback():
            return True
        service = InspectionService(self.root, cancelled=callback)
        for method, target, arguments in ((service.git_history, "git_history", ()), (service.conflicts, "git_conflicts", ("ordinary.py",)), (service.conflict_draft, "conflict_patch_draft", ("ordinary.py", "ours"))):
            with patch("app.tui.inspection." + target, return_value={"status": "cancelled"}) as operation:
                self.assertEqual(method(*arguments)["status"], "cancelled")
            self.assertIs(operation.call_args.kwargs["cancelled"], callback)

    def test_graph_cancellation_during_directory_scan_and_ast_walk(self):
        (self.root / "ordinary.py").write_text("import os\n", encoding="utf-8")
        cancelled = threading.Event()
        from app.tui.inspection import ast, list_files

        def list_then_cancel(*args, **kwargs):
            result = list_files(*args, **kwargs)
            cancelled.set()
            return result

        with patch("app.tui.inspection.list_files", side_effect=list_then_cancel):
            self.assertEqual(python_import_graph(self.root, cancelled=cancelled.is_set)["status"], "cancelled")
        cancelled.clear()
        original_walk = ast.walk

        def walk_then_cancel(tree):
            cancelled.set()
            return original_walk(tree)

        with patch("app.tui.inspection.ast.walk", side_effect=walk_then_cancel):
            self.assertEqual(python_import_graph(self.root, cancelled=cancelled.is_set)["status"], "cancelled")
        self.assertEqual(python_import_graph(self.root, deadline=time.monotonic() - 1)["status"], "timeout")
        self.assertEqual(python_import_graph(self.root, deadline=float("nan"))["status"], "denied")

    def test_graph_exact_resolution_does_not_claim_missing_module_is_local(self):
        package = self.root / "pkg"
        package.mkdir()
        (package / "__init__.py").write_text("", encoding="utf-8")
        (self.root / "use.py").write_text("import pkg.missing\nfrom pkg.missing import Name\n", encoding="utf-8")
        edges = self.service.import_graph()["edges"]
        self.assertTrue(edges)
        for edge in edges:
            self.assertEqual(edge["target"], "external:pkg.missing")
            self.assertEqual(edge["resolution"], "partial")
            self.assertEqual(edge["local_parent"], "pkg/__init__.py")
            self.assertTrue(edge["external"])

    def test_graph_src_root_resolves_absolute_and_relative_imports(self):
        package = self.root / "src" / "pkg"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("", encoding="utf-8")
        (package / "a.py").write_text("import pkg.b\nfrom . import b\n", encoding="utf-8")
        (package / "b.py").write_text("from pkg.a import Example\n", encoding="utf-8")
        result = self.service.import_graph()
        self.assertEqual(result["source_roots"], [".", "src"])
        self.assertIn(["src/pkg/a.py", "src/pkg/b.py"], result["cycles"])
        self.assertTrue(all(edge["resolution"] == "local" for edge in result["edges"]))
        self.assertTrue(any(node["module"] == "pkg.a" and node["source_root"] == "src" for node in result["nodes"]))

    def test_backend_failed_check_still_reports_attempt(self):
        backend = _Backend()
        service = InspectionService(self.root, backend=backend)
        with patch.object(backend, "check", side_effect=RuntimeError("fixture failed")):
            result = service.backend_status(check=True)
        self.assertTrue(result["checked"])
        self.assertEqual(result["error"]["code"], "backend_check_outcome_unknown")
        self.assertEqual(result["status"], "unknown")
        self.assertTrue(result["requires_reconciliation"])

    def test_inspection_requires_bounded_store_api(self):
        class UnboundedStore:
            def read_session(self, session_id):
                raise AssertionError("Unbounded read must never be used")

            def list_sessions(self):
                raise AssertionError("Unbounded list must never be used")

        service = InspectionService(self.root, store=UnboundedStore())
        self.assertEqual(service.sessions()["status"], "unavailable")
        self.assertEqual(service.session("1")["status"], "unavailable")


if __name__ == "__main__":
    unittest.main()
