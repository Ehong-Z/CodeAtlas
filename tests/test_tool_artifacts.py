import json
import os
from pathlib import Path
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor

from app.models.redaction import redaction_secrets
from app.tools.artifacts import ArtifactError, ArtifactStore


class ArtifactStoreTests(unittest.TestCase):
    def test_round_trip_redacts_before_disk_and_requires_matching_scope(self):
        with tempfile.TemporaryDirectory() as workspace, ArtifactStore(workspace, "run-one") as store:
            with redaction_secrets("synthetic-memory-key"):
                reference = store.put({"status": "ok", "api_key": "synthetic-assignment", "content": "synthetic-memory-key"})
            self.assertEqual(len(reference["artifact_id"]), 32)
            value = store.read(reference["artifact_id"], workspace=workspace, run_id="run-one")
            self.assertEqual(value["status"], "ok")
            self.assertNotIn("synthetic", json.dumps(value))
            self.assertNotIn("synthetic", next(store._directory.iterdir()).read_text(encoding="utf-8"))
            with self.assertRaises(ArtifactError):
                store.read(reference["artifact_id"], workspace=workspace, run_id="run-two")
            with tempfile.TemporaryDirectory() as other, self.assertRaises(ArtifactError):
                store.read(reference["artifact_id"], workspace=other, run_id="run-one")

    def test_invalid_unknown_and_path_ids_cannot_read_files(self):
        with tempfile.TemporaryDirectory() as workspace, ArtifactStore(workspace, "run") as store:
            for artifact_id in ("../outside", "/etc/passwd", "a" * 32, "0" * 33, None):
                with self.subTest(artifact_id=artifact_id), self.assertRaises(ArtifactError):
                    store.read(artifact_id, workspace=workspace, run_id="run")
            self.assertEqual(list(store._directory.iterdir()), [])

    def test_item_total_and_count_limits_never_publish_partial_artifacts(self):
        with tempfile.TemporaryDirectory() as workspace:
            with ArtifactStore(workspace, "run", max_item_bytes=50, max_total_bytes=60, max_items=2) as store:
                with self.assertRaises(ArtifactError):
                    store.put({"content": "x" * 80})
                first = store.put("x" * 25)
                second = store.put("y" * 25)
                with self.assertRaises(ArtifactError):
                    store.put("z")
                self.assertEqual(len(list(store._directory.iterdir())), 2)
                self.assertEqual(store.read(first["artifact_id"], workspace=workspace, run_id="run"), "x" * 25)
                self.assertNotEqual(first["artifact_id"], second["artifact_id"])
            with ArtifactStore(workspace, "run", max_item_bytes=40, max_total_bytes=40) as store:
                store.put("x" * 20)
                with self.assertRaises(ArtifactError):
                    store.put("y" * 20)
                self.assertEqual(len(list(store._directory.iterdir())), 1)

    def test_tampered_or_hardlinked_artifacts_are_rejected(self):
        with tempfile.TemporaryDirectory() as workspace, ArtifactStore(workspace, "run") as store:
            reference = store.put({"status": "ok"})
            target = store._directory / reference["artifact_id"]
            target.write_text('{"status":"modified"}', encoding="utf-8")
            with self.assertRaises(ArtifactError):
                store.read(reference["artifact_id"], workspace=workspace, run_id="run")
            second = store.put({"status": "ok"})
            target = store._directory / second["artifact_id"]
            alias = Path(workspace, "alias")
            alias.hardlink_to(target)
            with self.assertRaises(ArtifactError):
                store.read(second["artifact_id"], workspace=workspace, run_id="run")
            alias.unlink()

    def test_concurrent_writes_enforce_total_limit_and_unique_ids(self):
        with tempfile.TemporaryDirectory() as workspace, ArtifactStore(workspace, "run", max_items=3) as store:
            def write_once(index):
                try:
                    return store.put({"index": index})
                except ArtifactError:
                    return None
            with ThreadPoolExecutor(max_workers=8) as pool:
                references = [value for value in pool.map(write_once, range(20)) if value]
            self.assertEqual(len(references), 3)
            self.assertEqual(len({item["artifact_id"] for item in references}), 3)
            self.assertEqual(len(list(store._directory.iterdir())), 3)

    def test_parent_link_and_file_link_are_rejected_before_reads(self):
        with tempfile.TemporaryDirectory() as workspace, ArtifactStore(workspace, "run") as store:
            reference = store.put({"status": "ok"})
            target = store._directory / reference["artifact_id"]
            target.unlink()
            outside = Path(workspace, "outside.json")
            outside.write_text('{"private":"do not read"}', encoding="utf-8")
            try:
                target.symlink_to(outside)
            except OSError:
                from unittest.mock import patch
                target.write_text('{"status":"ok"}', encoding="utf-8")
                with patch.object(Path, "is_symlink", return_value=True), self.assertRaises(ArtifactError):
                    store.read(reference["artifact_id"], workspace=workspace, run_id="run")
            else:
                with self.assertRaises(ArtifactError):
                    store.read(reference["artifact_id"], workspace=workspace, run_id="run")
            self.assertEqual(outside.read_text(encoding="utf-8"), '{"private":"do not read"}')

    def test_write_failure_does_not_consume_capacity_or_leave_partial_file(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as workspace, ArtifactStore(workspace, "run", max_items=1) as store:
            with patch("app.tools.artifacts.os.open", side_effect=OSError("synthetic disk failure")), self.assertRaises(ArtifactError):
                store.put({"status": "ok"})
            self.assertEqual(list(store._directory.iterdir()), [])
            reference = store.put({"status": "ok"})
            self.assertEqual(store.read(reference["artifact_id"], workspace=workspace, run_id="run"), {"status": "ok"})

    def test_file_permissions_are_restricted_when_platform_supports_modes(self):
        with tempfile.TemporaryDirectory() as workspace, ArtifactStore(workspace, "run") as store:
            reference = store.put({"status": "ok"})
            if os.name != "nt":
                self.assertEqual((store._directory / reference["artifact_id"]).stat().st_mode & 0o777, 0o600)

    def test_close_removes_files_and_rejects_future_access(self):
        with tempfile.TemporaryDirectory() as workspace:
            store = ArtifactStore(workspace, "run")
            reference = store.put({"status": "ok"})
            directory = store._directory
            store.close()
            store.close()
            self.assertFalse(directory.exists())
            with self.assertRaises(ArtifactError):
                store.put("later")
            with self.assertRaises(ArtifactError):
                store.read(reference["artifact_id"], workspace=workspace, run_id="run")

    def test_invalid_values_and_limits_are_rejected(self):
        with tempfile.TemporaryDirectory() as workspace:
            for options in ({"max_items": True}, {"max_item_bytes": 0}, {"max_total_bytes": -1}, {"max_items": 10000}):
                with self.subTest(options=options), self.assertRaises(ValueError):
                    ArtifactStore(workspace, "run", **options)
            for run_id in (None, "", "r" * 129):
                with self.assertRaises(ValueError):
                    ArtifactStore(workspace, run_id)
            with ArtifactStore(workspace, "run") as store:
                for value in ({"bad": float("nan")}, {"bad": object()}, {1: "non-string-key"}):
                    with self.assertRaises(ArtifactError):
                        store.put(value)
                self.assertEqual(list(store._directory.iterdir()), [])
