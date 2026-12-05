from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
import importlib
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch


class PersistenceTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec("app.agent.persistence"), "SQLite persistence is missing")
        self.module = importlib.import_module("app.agent.persistence")
        self.records = importlib.import_module("app.agent.records")
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.parent = Path(self.directory.name).resolve()
        self.workspace = self.parent / "workspace"
        self.workspace.mkdir()
        self.state = self.parent / "state"
        self.store = self.module.SQLiteStore(self.state, workspace=self.workspace)
        self.addCleanup(self.store.close)
        self.session_id = "session-1"
        self.store.create_session(session_id=self.session_id, run_id="run-1", workspace=str(self.workspace), policy_version="phase4a-v1", task="private task sentinel-SECRET")
        self.checkpoint = {"workspace": str(self.workspace), "schema_version": 1, "policy_version": "phase4a-v1", "git_head": None, "git_head_status": "not_repository", "snapshot_sha256": "a" * 64, "snapshot_status": "captured", "files": [{"path": "module.py", "sha256": "b" * 64, "size_bytes": 3, "mode": 420}], "directories": ["."], "budgets": {"model_calls": 2}}
        self.operation = {"operation_id": "operation-1", "session_id": "approval-session", "run_id": "run-1", "workspace": str(self.workspace), "policy_version": "phase4a-v1", "actor": "private actor sentinel-SECRET", "action": "apply_patch", "arguments": {"request": {"content": "private body sentinel-SECRET"}}, "target_snapshot": "a" * 64, "status": "proposed", "created_at": 1234.0, "ttl_seconds": 300}

    def transition(self, status, expected=None, receipt=None):
        operation = deepcopy(self.operation)
        operation["status"] = status
        return self.store.transition_operation(self.session_id, operation, checkpoint=self.checkpoint, expected_status=expected, receipt=receipt)

    def test_create_reopen_and_five_record_types_are_durable(self):
        self.transition("proposed")
        self.transition("approved", "proposed")
        self.transition("executing", "approved")
        self.transition("succeeded", "executing", {"status": "succeeded", "result_sha256": "c" * 64, "exit_code": 0, "cleanup_confirmed": True, "tests_run": 1, "output": "private output sentinel-SECRET"})
        self.store.update_session(self.session_id, status="incomplete", payload={"answer": "private answer sentinel-SECRET"}, checkpoint=self.checkpoint)
        self.store.close()
        with self.module.SQLiteStore(self.state, workspace=self.workspace) as reopened:
            snapshot = reopened.read_session(self.session_id)
        self.assertEqual(snapshot["session"]["status"], "incomplete")
        self.assertEqual(snapshot["operations"][0]["status"], "succeeded")
        self.assertEqual(len(snapshot["receipts"]), 1)
        self.assertGreaterEqual(len(snapshot["checkpoints"]), 4)
        self.assertEqual(snapshot["checkpoints"][-1]["workspace"], str(self.workspace.resolve()))
        self.assertEqual(snapshot["checkpoints"][-1]["files"][0]["sha256"], "b" * 64)
        sequences = [event["sequence"] for event in snapshot["events"]]
        self.assertEqual(sequences, list(range(len(sequences))))
        for target in self.state.iterdir():
            if target.is_file():
                self.assertNotIn(b"sentinel-SECRET", target.read_bytes())

    def test_failure_halfway_through_transition_rolls_every_record_back(self):
        self.transition("proposed")
        self.transition("approved", "proposed")
        self.transition("executing", "approved")
        before = self.store.read_session(self.session_id)
        with patch.object(self.store, "_write_checkpoint", side_effect=sqlite3.OperationalError("injected write failure")):
            with self.assertRaises(self.module.PersistenceError):
                self.transition("succeeded", "executing", {"status": "succeeded"})
        after = self.store.read_session(self.session_id)
        self.assertEqual(after, before)
        self.store.close()
        with self.module.SQLiteStore(self.state, workspace=self.workspace) as reopened:
            snapshot = reopened.read_session(self.session_id)
        self.assertEqual(snapshot["operations"][0]["status"], "executing")
        self.assertEqual(snapshot["receipts"], [])

    def test_rollback_failure_closes_connection_and_stays_a_persistence_error(self):
        class BrokenConnection:
            in_transaction = True
            closed = False

            def execute(self, statement):
                if statement == "ROLLBACK":
                    raise sqlite3.OperationalError("rollback failed")

            def close(self):
                self.closed = True

        broken = BrokenConnection()
        with patch.object(self.store, "_connection", broken):
            with self.assertRaises(self.module.PersistenceError):
                with self.store._transaction():
                    raise sqlite3.OperationalError("write failed")
            self.assertTrue(broken.closed)

    def test_compare_and_swap_blocks_duplicate_execution_and_terminal_overwrite(self):
        self.transition("proposed")
        self.transition("approved", "proposed")

        def consume():
            with self.module.SQLiteStore(self.state, workspace=self.workspace) as other:
                operation = {**self.operation, "status": "executing"}
                try:
                    other.transition_operation(self.session_id, operation, checkpoint=self.checkpoint, expected_status="approved")
                    return "accepted"
                except self.module.PersistenceConflict:
                    return "rejected"

        with ThreadPoolExecutor(max_workers=2) as executor:
            self.assertCountEqual(list(executor.map(lambda ignored: consume(), range(2))), ["accepted", "rejected"])
        self.transition("unknown", "executing", {"status": "unknown"})
        with self.assertRaises(self.module.PersistenceConflict):
            self.transition("executing", "unknown")

    def test_executing_terminal_requires_a_matching_receipt(self):
        self.transition("proposed")
        self.transition("approved", "proposed")
        self.transition("executing", "approved")
        before = self.store.read_session(self.session_id)
        for receipt in (None, {}, {"status": "failed"}, {"status": "sentinel-SECRET"}):
            with self.subTest(receipt=receipt), self.assertRaises(self.module.PersistenceError):
                self.transition("succeeded", "executing", receipt)
            self.assertEqual(self.store.read_session(self.session_id), before)
        self.transition("succeeded", "executing", {"status": "succeeded"})

    def test_cancellation_before_execution_can_omit_receipt(self):
        self.transition("proposed")
        self.transition("cancelled", "proposed")
        self.assertEqual(self.store.read_session(self.session_id)["receipts"], [])

    def test_cross_session_workspace_and_run_changes_are_rejected(self):
        self.transition("proposed")
        self.store.create_session(session_id="session-2", run_id="run-2", workspace=str(self.workspace), policy_version="phase4a-v1")
        with self.assertRaises(self.module.PersistenceConflict):
            self.store.transition_operation("session-2", {**self.operation, "status": "approved"}, checkpoint=self.checkpoint, expected_status="proposed")
        for updates in ({"run_id": "other"}, {"workspace": str(self.parent)}, {"policy_version": "changed"}):
            with self.subTest(updates=updates), self.assertRaises(self.module.PersistenceConflict):
                self.store.transition_operation(self.session_id, {**self.operation, **updates, "status": "approved"}, checkpoint=self.checkpoint, expected_status="proposed")

    def test_arbitrary_event_text_is_summarized_not_stored(self):
        event = self.store.append_event(self.session_id, "sentinel-SECRET", payload={"call_id": "sentinel-SECRET", "tool_name": "sentinel-SECRET", "status": "succeeded", "nested": {"password": "sentinel-SECRET"}})
        self.assertEqual(event["type"], "custom")
        self.assertNotIn("sentinel-SECRET", json.dumps(self.store.read_session(self.session_id)))
        for target in self.state.iterdir():
            if target.is_file():
                self.assertNotIn(b"sentinel-SECRET", target.read_bytes())

    def test_preview_records_an_atomic_event_link_without_reauthorizing(self):
        self.transition("proposed")
        self.store.transition_operation(self.session_id, self.operation, checkpoint=self.checkpoint, expected_status="proposed", event_type="operation_previewed")
        snapshot = self.store.read_session(self.session_id)
        event = snapshot["events"][-1]
        self.assertEqual(event["type"], "operation_previewed")
        self.assertEqual(event["operation_id"], self.operation["operation_id"])
        self.assertEqual(event["revision"], 1)
        self.assertEqual(snapshot["operations"][0]["status"], "proposed")
        self.assertEqual(snapshot["checkpoints"][-1]["event_id"], event["event_id"])
        with self.assertRaises(self.module.PersistenceConflict):
            self.store.transition_operation(self.session_id, self.operation, checkpoint=self.checkpoint, expected_status="proposed")

    def test_changed_immutable_operation_data_is_rejected(self):
        self.transition("proposed")
        for updates in ({"actor": "changed"}, {"session_id": "changed"}, {"action": "run_tests"}, {"arguments": {"changed": True}}, {"target_snapshot": "changed"}, {"created_at": 9999}, {"ttl_seconds": 1}):
            with self.subTest(updates=updates), self.assertRaises(self.module.PersistenceConflict):
                self.store.transition_operation(self.session_id, {**self.operation, **updates, "status": "approved"}, checkpoint=self.checkpoint, expected_status="proposed")
        self.assertEqual(self.store.read_session(self.session_id)["operations"][0]["status"], "proposed")

    def test_unknown_checkpoint_and_receipt_fields_do_not_reach_disk(self):
        checkpoint = deepcopy(self.checkpoint)
        checkpoint["unknown"] = "sentinel-SECRET"
        checkpoint["files"][0]["content"] = "sentinel-SECRET"
        checkpoint["budgets"]["sentinel-SECRET"] = "sentinel-SECRET"
        self.store.append_event(self.session_id, "message_recorded", payload={"status": "sentinel-SECRET", "count": "sentinel-SECRET"}, checkpoint=checkpoint)
        self.transition("proposed")
        self.transition("approved", "proposed")
        self.transition("executing", "approved")
        self.transition("failed", "executing", {"status": "unavailable", "exit_code": 1, "error": {"message": "sentinel-SECRET"}, "cleanup_confirmed": False})
        snapshot = self.store.read_session(self.session_id)
        self.assertEqual(snapshot["receipts"][0]["status"], "unavailable")
        self.assertEqual(snapshot["receipts"][0]["exit_code"], 1)
        self.assertNotIn("sentinel-SECRET", json.dumps(snapshot))
        for target in self.state.iterdir():
            if target.is_file():
                self.assertNotIn(b"sentinel-SECRET", target.read_bytes())

    def test_runtime_receipt_keeps_only_bounded_versions_and_boolean_checks(self):
        runtime = {"client_version": "29.0.1", "server_version": "1" * 65, "python_version": "3.14.10/private-sentinel-SECRET", "checks": {"root_readonly": True, "network_none": False, "seccomp": 1, "private": "sentinel-SECRET"}, "cleanup_confirmed": "sentinel-SECRET", "private": "sentinel-SECRET"}
        self.transition("proposed")
        self.transition("approved", "proposed")
        self.transition("executing", "approved")
        self.transition("failed", "executing", {"status": "failed", "runtime": runtime})
        receipt = self.store.read_session(self.session_id)["receipts"][0]
        self.assertEqual(receipt["runtime"], {"client_version": "29.0.1", "checks": {"root_readonly": True, "network_none": False}})
        for target in self.state.iterdir():
            if target.is_file():
                self.assertNotIn(b"sentinel-SECRET", target.read_bytes())

    def test_sidecar_hard_link_added_after_open_is_rejected_before_write(self):
        external = self.parent / "external-journal"
        external.write_bytes(b"unchanged")
        journal = self.state / "state.sqlite3-journal"
        try:
            os.link(external, journal)
        except (OSError, NotImplementedError):
            self.skipTest("Hard links unavailable")
        with self.assertRaises(self.module.PersistenceError):
            self.store.append_event(self.session_id, "run_started")
        self.assertEqual(external.read_bytes(), b"unchanged")

    def test_foreign_key_and_event_sequence_constraints_reject_invalid_rows(self):
        with closing(sqlite3.connect(self.store.db_path)) as connection:
            connection.execute("PRAGMA foreign_keys=ON")
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("INSERT INTO events VALUES (?, ?, ?, ?, ?, ?)", ("event-x", "missing-session", 0, "custom", 1.0, "{}"))
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("INSERT INTO events VALUES (?, ?, ?, ?, ?, ?)", ("event-y", self.session_id, 0, "custom", 1.0, "{}"))
            connection.rollback()

    def test_unknown_schema_and_corrupt_database_are_not_recreated(self):
        self.store.close()
        with closing(sqlite3.connect(self.state / "state.sqlite3")) as connection:
            connection.execute("PRAGMA user_version=999")
        before = (self.state / "state.sqlite3").read_bytes()
        with self.assertRaises(self.module.PersistenceError):
            self.module.SQLiteStore(self.state, workspace=self.workspace)
        self.assertEqual((self.state / "state.sqlite3").read_bytes(), before)
        corrupt = self.parent / "corrupt"
        corrupt.mkdir()
        (corrupt / "state.sqlite3").write_bytes(b"invalid database")
        with self.assertRaises(self.module.PersistenceError):
            self.module.SQLiteStore(corrupt, workspace=self.workspace)
        self.assertEqual((corrupt / "state.sqlite3").read_bytes(), b"invalid database")

    def test_state_directory_inside_workspace_and_database_hard_links_are_rejected(self):
        with self.assertRaises(self.module.PersistenceError):
            self.module.SQLiteStore(self.workspace / "state", workspace=self.workspace)
        self.store.close()
        alias = self.parent / "database-alias"
        try:
            os.link(self.state / "state.sqlite3", alias)
        except (OSError, NotImplementedError):
            self.skipTest("Hard links unavailable")
        with self.assertRaises(self.module.PersistenceError):
            self.module.SQLiteStore(self.state, workspace=self.workspace)

    def test_state_directory_and_sidecar_symlinks_are_rejected(self):
        self.store.close()
        link = self.parent / "state-link"
        try:
            link.symlink_to(self.state, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("Symbolic links unavailable")
        with self.assertRaises(self.module.PersistenceError):
            self.module.SQLiteStore(link, workspace=self.workspace)
        external = self.parent / "external"
        external.write_bytes(b"unchanged")
        (self.state / "state.sqlite3-journal").symlink_to(external)
        with self.assertRaises(self.module.PersistenceError):
            self.module.SQLiteStore(self.state, workspace=self.workspace)
        self.assertEqual(external.read_bytes(), b"unchanged")

    def test_foreign_keys_enforced_and_future_session_cannot_rebind_existing_id(self):
        with closing(sqlite3.connect(self.store.db_path)) as connection:
            connection.execute("PRAGMA foreign_keys=ON")
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])
        with self.assertRaises(self.module.PersistenceConflict):
            self.store.create_session(session_id=self.session_id, run_id="changed", workspace=str(self.workspace), policy_version="phase4a-v1")

    def test_checkpoint_order_uses_event_sequence_when_clock_ties(self):
        with patch.object(self.records, "time", return_value=1000.0), patch.object(self.records, "uuid4", side_effect=["event-first", "z-checkpoint", "event-second", "a-checkpoint"]):
            for count in (1, 2):
                checkpoint = {**self.checkpoint, "budgets": {"model_calls": count}}
                self.store.append_event(self.session_id, "model_finished", checkpoint=checkpoint)
        checkpoints = self.store.read_session(self.session_id)["checkpoints"]
        self.assertEqual([entry["budgets"]["model_calls"] for entry in checkpoints], [1, 2])

    def test_receipt_order_uses_event_sequence_when_clock_ties(self):
        operations = [{**self.operation, "operation_id": identifier} for identifier in ("operation-first", "operation-second")]
        for operation in operations:
            for status, expected in (("proposed", None), ("approved", "proposed"), ("executing", "approved")):
                self.store.transition_operation(self.session_id, {**operation, "status": status}, checkpoint=self.checkpoint, expected_status=expected)
        with patch.object(self.records, "time", return_value=1000.0), patch.object(self.records, "uuid4", side_effect=["event-first", "z-checkpoint", "z-receipt", "event-second", "a-checkpoint", "a-receipt"]):
            for operation in operations:
                self.store.transition_operation(self.session_id, {**operation, "status": "succeeded"}, checkpoint=self.checkpoint, expected_status="executing", receipt={"status": "succeeded"})
        receipts = self.store.read_session(self.session_id)["receipts"]
        self.assertEqual([entry["operation_id"] for entry in receipts], ["operation-first", "operation-second"])

    def test_operation_keeps_valid_target_digest_for_checkpoint_comparison(self):
        self.transition("proposed")
        records = self.store.read_session(self.session_id)
        self.assertEqual(records["operations"][0]["target_snapshot_sha256"], records["checkpoints"][0]["snapshot_sha256"])

    def test_only_known_tool_names_are_kept_as_metadata(self):
        self.store.append_event(self.session_id, "tool_started", payload={"tool_name": "rules"})
        event = self.store.read_session(self.session_id)["events"][-1]
        self.assertEqual(event.get("tool_name"), "rules")


class ClosedConnectionTests(unittest.TestCase):
    def test_closed_store_cannot_supply_database_connection(self):
        module = importlib.import_module("app.agent.persistence")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            workspace = root / "workspace"
            workspace.mkdir()
            store = module.SQLiteStore(root / "state", workspace=workspace)
            store.close()
            with self.assertRaises(module.PersistenceError):
                _ = store._database


if __name__ == "__main__":
    unittest.main()
