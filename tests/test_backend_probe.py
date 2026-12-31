import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from app.execution.docker import DockerBackend
from app.execution.gate import ExecutionGate
from app.execution.process import ProcessResult
from app.agent.persistence import SQLiteStore
from app.policy.authorization import AuthorizationContext


IMAGE = "sha256:" + "a" * 64
CHECKS = ("non_root", "root_readonly", "workspace_tmpfs", "temporary_tmpfs", "writable_workspace", "network_none", "no_docker_socket", "seccomp", "no_new_privileges", "capabilities_dropped", "memory_limit", "pids_limit", "cpu_limit", "file_limit", "core_limit", "network_egress_blocked", "dns_blocked", "host_management_blocked")


class BackendProbeTests(unittest.TestCase):
    def test_docker_capabilities_declare_enforced_limits(self):
        backend = DockerBackend(IMAGE, executable=sys.executable)
        capabilities = backend.capabilities()
        self.assertTrue(capabilities["isolation"])
        self.assertEqual(capabilities["network"], "none")
        self.assertEqual(capabilities["resource_limits"]["memory_mb"], 256)
        self.assertFalse(capabilities["host_mounts"])

    def invoke(self, *, probe=None, cleanup=None, client=None, execution=None, info_changes=None, absent=False):
        backend = DockerBackend(IMAGE, executable=sys.executable)
        info = {"OSType": "linux", "ServerVersion": "29.0.0", "Warnings": [], "MemoryLimit": True, "SwapLimit": True, "PidsLimit": True, "CpuCfsQuota": True, "SecurityOptions": ["name=seccomp,profile=builtin"]}
        info.update(info_changes or {})
        image = {"Id": IMAGE, "Os": "linux", "Config": {"Volumes": None, "OnBuild": None}}
        probe = probe if probe is not None else {"python_version": "3.14.10", "checks": dict.fromkeys(CHECKS, True)}
        calls = []

        resource = {}

        def call(instance, config, *arguments, **options):
            calls.append((arguments, options))
            if arguments[0] == "info":
                return ProcessResult(0, json.dumps(info).encode())
            if arguments[:2] == ("image", "inspect"):
                return ProcessResult(0, json.dumps([image]).encode())
            if arguments[0] == "version":
                return client or ProcessResult(0, b'{"Version":"29.0.1"}')
            if arguments[0] == "run":
                resource["name"] = arguments[arguments.index("--name") + 1]
                resource["labels"] = dict(arguments[index + 1].split("=", 1) for index, item in enumerate(arguments) if item == "--label")
                return execution or ProcessResult(0, json.dumps(probe).encode())
            if arguments[:2] == ("container", "inspect"):
                if absent:
                    return ProcessResult(1, b"not found")
                return ProcessResult(0, json.dumps([{"Id": "c" * 64, "Name": "/" + resource["name"], "Image": IMAGE, "Config": {"Image": IMAGE, "Labels": resource["labels"]}, "State": {"Status": "exited", "ExitCode": 0, "OOMKilled": False, "Error": ""}}]).encode())
            if arguments[0] == "rm":
                return cleanup or ProcessResult(0, b"")
            if arguments[:2] == ("container", "ls"):
                return ProcessResult(0, b"" if absent else b"container-still-present")
            raise AssertionError(arguments)

        identity = backend.identity()
        with patch.object(DockerBackend, "_call", new=call):
            result = backend.check()
        self.assertEqual(identity, backend.identity())
        return result, calls

    def test_ready_requires_actual_runtime_probe_and_records_versions(self):
        result, calls = self.invoke()
        self.assertEqual(result["status"], "ready")
        self.assertTrue(any(arguments[0] == "run" for arguments, options in calls))
        self.assertEqual(result["runtime"]["client_version"], "29.0.1")
        self.assertEqual(result["runtime"]["server_version"], "29.0.0")
        self.assertEqual(result["runtime"]["python_version"], "3.14.10")
        self.assertTrue(result["runtime"]["cleanup_confirmed"])

    def test_runtime_probe_enforces_same_isolation_flags_as_tests(self):
        result, calls = self.invoke()
        probe = next(arguments for arguments, options in calls if arguments[0] == "run")
        tests = DockerBackend(IMAGE, executable=sys.executable)._run_arguments("fixture", {})
        for flag in ("--pull=never", "--network=none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges=true", "--pids-limit=64", "--memory=256m", "--memory-swap=256m", "--cpus=1", "--user=65534:65534", "--entrypoint=/usr/local/bin/python3"):
            self.assertIn(flag, probe)
            self.assertIn(flag, tests)
        self.assertTrue(any(arguments[0] == "rm" for arguments, options in calls))

    def test_missing_false_or_truthy_isolation_evidence_never_enables_execution(self):
        for check in CHECKS:
            for value in (False, None, "true", 1):
                checks = dict.fromkeys(CHECKS, True)
                checks[check] = value
                with self.subTest(check=check, value=value):
                    result, calls = self.invoke(probe={"python_version": "3.14.10", "checks": checks})
                    self.assertEqual(result["status"], "unavailable")
                    self.assertFalse(result["execution_enabled"])

    def test_invalid_python_runtime_is_rejected(self):
        for version in ("3.11.9", None, "garbage", True):
            with self.subTest(version=version):
                result, calls = self.invoke(probe={"python_version": version, "checks": dict.fromkeys(CHECKS, True)})
                self.assertEqual(result["status"], "unavailable")

    def test_probe_failures_and_interruption_are_cleaned(self):
        for reason in (None, "timeout", "cancelled", "output_limit", "spawn_failed"):
            with self.subTest(reason=reason):
                result, calls = self.invoke(execution=ProcessResult(127, b"untrusted error text", reason))
                self.assertNotEqual(result["status"], "ready")
                self.assertFalse(result["execution_enabled"])
                self.assertTrue(any(arguments[0] == "rm" for arguments, options in calls))
                self.assertNotIn("untrusted error text", json.dumps(result))

    def test_probe_cleanup_loss_is_unknown_even_after_success(self):
        result, calls = self.invoke(cleanup=ProcessResult(1, b"failed"))
        self.assertEqual(result["status"], "unknown")
        self.assertFalse(result["execution_enabled"])
        self.assertEqual(result["error"]["code"], "cleanup_unconfirmed")
        self.assertTrue(result.get("container", "").startswith("codeatlas-probe-"))
        probe = next(arguments for arguments, options in calls if arguments[0] == "run")
        self.assertEqual(result["container"], probe[probe.index("--name") + 1])

    def test_plain_nonzero_probe_disconnect_and_absence_cannot_confirm_cleanup(self):
        result, calls = self.invoke(execution=ProcessResult(1, b"EOF"), absent=True)
        self.assertEqual(result["status"], "unknown")
        self.assertFalse(result["cleanup_confirmed"])
        self.assertEqual(result["error"]["code"], "cleanup_unconfirmed")
        self.assertFalse(any(arguments[0] == "rm" for arguments, _ in calls))

    def test_gate_preserves_verified_runtime_in_durable_receipt(self):
        runtime = {"client_version": "29.0.1", "server_version": "29.0.0", "python_version": "3.14.10", "checks": dict.fromkeys(CHECKS, True), "cleanup_confirmed": True, "private": "must-not-persist"}
        result = {"status": "succeeded", "exit_code": 0, "cleanup_confirmed": True, "tests_run": 2, "runtime": runtime}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            workspace.mkdir()
            (workspace / "test_example.py").write_text("fixture", encoding="utf-8")
            with SQLiteStore(root / "state", workspace=workspace) as store:
                gate = ExecutionGate(AuthorizationContext("fixture-user", "fixture-run", str(workspace)), DockerBackend(IMAGE, executable=sys.executable), store=store)
                self.addCleanup(gate.close)
                proposal = gate.propose_tests({"paths": ["."], "start_directory": "."})
                operation_id = proposal["operation_id"]
                gate.preview(operation_id, emit=lambda preview: None)
                gate.confirm(operation_id)
                with patch.object(DockerBackend, "run_tests", return_value=result):
                    self.assertEqual(gate.execute(operation_id)["status"], "succeeded")
                receipt = store.read_session(gate.approvals.session_id)["receipts"][0]
                self.assertEqual(receipt["tests_run"], 2)
                self.assertEqual(receipt["runtime"]["python_version"], "3.14.10")
                self.assertTrue(receipt["runtime"]["checks"]["root_readonly"])
                self.assertNotIn("must-not-persist", json.dumps(receipt))

    def test_missing_client_version_stops_before_probe(self):
        result, calls = self.invoke(client=ProcessResult(0, b"{}"))
        self.assertEqual(result["status"], "unavailable")
        self.assertFalse(any(arguments[0] == "run" for arguments, options in calls))


if __name__ == "__main__":
    unittest.main()
