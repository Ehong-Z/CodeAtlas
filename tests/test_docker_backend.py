from copy import deepcopy
import io
import json
import os
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace
import subprocess

from app.execution.docker import BOOTSTRAP, DockerBackend
from app.execution.process import ProcessResult
from app.execution.snapshot import capture_snapshot


IMAGE = "sha256:" + "a" * 64


class DockerBackendTests(unittest.TestCase):
    def setUp(self):
        runtime = patch.object(DockerBackend, "_runtime_check", create=True, return_value={"status": "ready", "runtime": {"client_version": "fixture-client", "python_version": "3.14.10"}})
        runtime.start()
        self.addCleanup(runtime.stop)

    def backend(self):
        return DockerBackend(IMAGE, executable=sys.executable)

    def ready_responses(self):
        info = {"OSType": "linux", "ServerVersion": "29.0.0", "Warnings": [], "MemoryLimit": True, "SwapLimit": True, "PidsLimit": True, "CpuCfsQuota": True, "SecurityOptions": ["name=seccomp,profile=builtin"]}
        image = {"Id": IMAGE, "Os": "linux", "Config": {"Volumes": None, "OnBuild": None}}
        return info, image

    @staticmethod
    def response(payload, returncode=0, reason=None):
        return ProcessResult(returncode, json.dumps(payload).encode("utf-8"), reason)

    def test_only_immutable_local_image_ids_are_allowed(self):
        for image in ("python:3.12", "python@sha256:" + "a" * 64, "sha256:short", IMAGE.upper()):
            with self.subTest(image=image), self.assertRaises(ValueError):
                DockerBackend(image)

    def test_missing_backend_never_starts_any_process(self):
        with patch("app.execution.docker.Path.is_file", return_value=False), patch("app.execution.docker.run_bounded_process") as run:
            backend = DockerBackend(IMAGE)
            self.assertEqual(backend.check()["status"], "unavailable")
            self.assertEqual(backend.run_tests(SimpleNamespace(workspace_root=Path.cwd()), {})["status"], "unavailable")
        run.assert_not_called()

    def test_executable_must_be_trusted_absolute_path_outside_workspace(self):
        with self.assertRaises(ValueError):
            DockerBackend(IMAGE, executable="docker")
        with self.assertRaises(ValueError):
            DockerBackend(IMAGE, executable=str(Path(sys.executable).parent / "missing-docker.exe"))
        backend = self.backend()
        with self.assertRaises(ValueError):
            backend.validate_workspace(Path(sys.executable).parent)
        self.assertEqual(backend.identity()["executable"], str(Path(sys.executable).resolve()))

    def test_probe_requires_linux_resource_limits_and_seccomp(self):
        original, image = self.ready_responses()
        cases = (
            {"OSType": "windows"},
            {"MemoryLimit": False},
            {"MemoryLimit": "false"},
            {"PidsLimit": False},
            {"PidsLimit": "false"},
            {"CpuCfsQuota": False},
            {"CpuCfsQuota": "false"},
            {"Warnings": ["resource accounting unavailable"]},
            {"SecurityOptions": []},
            {"SecurityOptions": ["name=seccomp,profile=unconfined"]},
        )
        for changes in cases:
            info = {**original, **changes}
            with self.subTest(changes=changes), patch.object(DockerBackend, "_call", side_effect=[self.response(info), self.response([image])]):
                self.assertEqual(self.backend().check()["status"], "unavailable")

    def test_implicit_volumes_and_wrong_image_are_rejected(self):
        info, original = self.ready_responses()
        for changes in ({"Id": "sha256:" + "b" * 64}, {"Os": "windows"}, {"Config": {"Volumes": {"/workspace": {}}}}, {"Config": {"OnBuild": ["RUN anything"]}}):
            image = {**original, **changes}
            with self.subTest(changes=changes), patch.object(DockerBackend, "_call", side_effect=[self.response(info), self.response([image])]):
                self.assertEqual(self.backend().check()["status"], "unavailable")

    def test_probe_requires_explicit_swap_accounting_support(self):
        original, image = self.ready_responses()
        for swap_limit in (False, None, 0, "true"):
            info = {**original, "SwapLimit": swap_limit}
            if swap_limit is None:
                del info["SwapLimit"]
            with self.subTest(swap_limit=swap_limit), patch.object(DockerBackend, "_call", side_effect=[self.response(info), self.response([image])]):
                self.assertEqual(self.backend().check()["status"], "unavailable")

    def test_malformed_metadata_is_fail_closed(self):
        info, image = self.ready_responses()
        for server, images in (([], [image]), (info, []), (info, [[]]), (info, [{**image, "Config": []}])):
            with self.subTest(server=server, images=images), patch.object(DockerBackend, "_call", side_effect=[self.response(server), self.response(images)]):
                self.assertEqual(self.backend().check()["status"], "unavailable")

    def test_run_flags_disallow_host_mounts_network_privileges_and_implicit_pull(self):
        arguments = self.backend()._run_arguments("codeatlas-fixture", {"paths": ["tests"], "start_directory": "tests", "pattern": "test*.py"})
        for flag in ("--pull=never", "--network=none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges=true", "--pids-limit=64", "--memory=256m", "--memory-swap=256m", "--cpus=1", "--user=65534:65534", "--no-healthcheck", "--log-driver=none", "--init"):
            self.assertIn(flag, arguments)
        for prefix in ("--volume", "--mount", "--device", "--privileged", "--env-file", "--pid=host", "--pid=private"):
            self.assertFalse(any(argument.startswith(prefix) for argument in arguments), prefix)
        self.assertIn("--entrypoint=/usr/local/bin/python3", arguments)
        self.assertIn(BOOTSTRAP, arguments)
        self.assertEqual(arguments[arguments.index(IMAGE) + 1:arguments.index(IMAGE) + 4], ["-I", "-S", "-B"])
        self.assertTrue(all("noexec" in arguments[index + 1] for index, argument in enumerate(arguments) if argument == "--tmpfs"))

    def test_client_ignores_ambient_docker_context_and_credentials(self):
        with patch.dict(os.environ, {"DOCKER_HOST": "tcp://attacker:2375", "DOCKER_CONFIG": "/private/docker", "DOCKER_AUTH_CONFIG": "secret", "HOME": "/private/home", "TOKEN": "secret"}):
            environment = self.backend()._environment()
            command = self.backend()._command("fresh-config", "info")
        self.assertFalse(set(environment) & {"DOCKER_HOST", "DOCKER_CONFIG", "DOCKER_AUTH_CONFIG", "HOME", "TOKEN"})
        self.assertEqual(command[1:3], ["--config", "fresh-config"])
        self.assertIn("--host", command)
        self.assertNotIn("tcp://attacker:2375", command)

    def run_with_calls(self, cleanup_responses, execution=None, *, probe_responses=None, cancelled=None, deadline=None):
        info, image = self.ready_responses()
        calls = []
        responses = list(probe_responses) if probe_responses is not None else [self.response(info), self.response([image])]
        responses.extend([execution or ProcessResult(0, b"OK\n"), *cleanup_responses])

        def call(backend, config, *arguments, **options):
            calls.append((arguments, deepcopy(options)))
            return responses.pop(0)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "tests").mkdir()
            (root / "tests" / "test_example.py").write_text("fixture", encoding="utf-8")
            snapshot = capture_snapshot(root, ["tests"])
            with patch.object(DockerBackend, "_call", new=call):
                result = self.backend().run_tests(snapshot, {"paths": ["tests"], "start_directory": "tests", "pattern": "test*.py"}, cancelled=cancelled, deadline=deadline)
        return result, calls

    def test_run_probes_preserve_cancellation_and_deadline(self):
        def cancelled():
            return False
        deadline = 12345.0
        result, calls = self.run_with_calls([ProcessResult(0, b"")], cancelled=cancelled, deadline=deadline)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(calls[0][0][0], "info")
        self.assertEqual(calls[1][0][:2], ("image", "inspect"))
        for arguments, options in calls[:2]:
            with self.subTest(probe=arguments):
                self.assertIs(options.get("cancelled"), cancelled)
                self.assertEqual(options.get("deadline"), deadline)

    def test_probe_interruption_stops_before_execution_and_cleanup(self):
        info, _ = self.ready_responses()
        for probe_index in (0, 1):
            for reason, status in (("cancelled", "cancelled"), ("timeout", "failed")):
                responses = [self.response(info)] * probe_index + [ProcessResult(-1, b"partial", reason)]
                with self.subTest(probe_index=probe_index, reason=reason):
                    result, calls = self.run_with_calls([], probe_responses=responses, cancelled=lambda: False, deadline=12345.0)
                    self.assertEqual(len(calls), probe_index + 1)
                    self.assertFalse(any(arguments[0] in ("run", "rm") for arguments, _ in calls))
                    self.assertEqual(result["status"], status)
                    self.assertFalse(result["execution_enabled"])
                    self.assertEqual(result["error"]["code"], reason)

    def test_success_requires_cleanup_and_sends_only_captured_tar(self):
        result, calls = self.run_with_calls([ProcessResult(0, b"")])
        self.assertEqual(result["status"], "succeeded")
        self.assertTrue(result["cleanup_confirmed"])
        execution, options = calls[2]
        self.assertEqual(execution[0], "run")
        self.assertIn(b"workspace/tests/test_example.py", options["input_bytes"])
        self.assertEqual(calls[3][0][:3], ("rm", "--force", "--volumes"))

    def test_unconfirmed_cleanup_never_reports_success_or_safe_failure(self):
        for execution in (ProcessResult(0, b"OK"), ProcessResult(-1, b"partial", "cancelled")):
            result, calls = self.run_with_calls([ProcessResult(1, b"error"), ProcessResult(0, b"container-id\n")], execution)
            self.assertEqual(result["status"], "unknown")
            self.assertFalse(result["cleanup_confirmed"])
            self.assertEqual(result["error"]["code"], "cleanup_unconfirmed")
            if execution.reason is None:
                self.assertEqual(calls[4][0][:3], ("container", "ls", "--all"))
            else:
                self.assertEqual(len(calls), 4)

    def test_absence_probe_confirms_cleanup_after_missing_container(self):
        result, _ = self.run_with_calls([ProcessResult(1, b"not found"), ProcessResult(0, b"")], ProcessResult(125, b"run rejected"))
        self.assertEqual(result["status"], "failed")
        self.assertTrue(result["cleanup_confirmed"])
        self.assertEqual(result["exit_code"], 125)

    def test_absence_probe_cannot_confirm_interrupted_daemon_request(self):
        for reason in ("cancelled", "timeout", "output_limit", "spawn_failed", "read_failed"):
            with self.subTest(reason=reason):
                result, _ = self.run_with_calls([ProcessResult(1, b"not found"), ProcessResult(0, b"")], ProcessResult(-1, b"partial", reason))
                self.assertEqual(result["status"], "unknown")
                self.assertFalse(result["cleanup_confirmed"])
                self.assertEqual(result["error"]["code"], "cleanup_unconfirmed")

    def test_cancel_and_output_limit_are_reported_after_cleanup(self):
        for reason, status in (("cancelled", "cancelled"), ("timeout", "failed"), ("output_limit", "failed")):
            with self.subTest(reason=reason):
                result, _ = self.run_with_calls([ProcessResult(0, b"")], ProcessResult(-1, b"partial", reason))
                self.assertEqual(result["status"], status)
                self.assertTrue(result["cleanup_confirmed"])
                self.assertEqual(result["error"]["code"], reason)

    def test_test_count_is_not_inferred_from_exit_zero_or_untrusted_summary(self):
        for output in (b"OK\n", b"Ran 3 tests in 0.001s\n\nOK\n"):
            with self.subTest(output=output):
                result, _ = self.run_with_calls([ProcessResult(0, b"")], ProcessResult(0, output))
                self.assertIsNone(result.get("tests_run"))

    def test_structured_test_count_preserves_zero_and_rejects_invalid_counts(self):
        cases = ((0, 0), (3, 3), (True, None), (-1, None), ("3", None), (None, None))
        for count, expected in cases:
            output = b"progress\nCODEATLAS_TEST_RESULT=" + json.dumps({"tests_run": count}).encode("utf-8") + b"\n"
            with self.subTest(count=count):
                result, _ = self.run_with_calls([ProcessResult(0, b"")], ProcessResult(0, output))
                self.assertIn("tests_run", result)
                self.assertEqual(result["tests_run"], expected)

    def test_trusted_runner_ignores_workspace_unittest_and_sitecustomize(self):
        import app.execution.docker as docker_module

        self.assertTrue(hasattr(docker_module, "TEST_RUNNER"), "fixed isolated unittest runner is missing")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "unittest.py").write_text("raise SystemExit('workspace unittest must not load')\n", encoding="utf-8")
            (root / "sitecustomize.py").write_text("raise SystemExit('workspace sitecustomize must not load')\n", encoding="utf-8")
            (root / "test_example.py").write_text("import unittest\nclass Example(unittest.TestCase):\n    def test_one(self):\n        self.assertEqual(2 + 2, 4)\n", encoding="utf-8")
            arguments = json.dumps({"start_directory": ".", "pattern": "test_example.py"})
            process = subprocess.run([sys.executable, "-I", "-S", "-B", "-c", docker_module.TEST_RUNNER, arguments], cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=5)
        self.assertEqual(process.returncode, 0, process.stdout)
        self.assertIn(b'CODEATLAS_TEST_RESULT={"tests_run":1}', process.stdout)

    def test_bootstrap_keeps_worker_output_and_test_receipt_on_one_stream(self):
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w"):
            pass
        bootstrap = BOOTSTRAP.replace("root=pathlib.Path('/workspace')", "root=pathlib.Path.cwd()")
        for expected_exit in (0, 1):
            with self.subTest(expected_exit=expected_exit), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                source = "import sys,unittest\nclass Example(unittest.TestCase):\n    def test_one(self):\n        print('stdout evidence', flush=True)\n        print('stderr evidence', file=sys.stderr, flush=True)\n        self.assertEqual(0, " + str(expected_exit) + ")\n"
                (root / "test_example.py").write_text(source, encoding="utf-8")
                arguments = json.dumps({"start_directory": ".", "pattern": "test_example.py"})
                process = subprocess.run([sys.executable, "-I", "-S", "-B", "-c", bootstrap, arguments], cwd=root, input=archive.getvalue(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5)
                self.assertEqual(process.returncode, expected_exit, process.stdout + process.stderr)
                self.assertEqual(process.stderr, b"")
                self.assertIn(b"stdout evidence", process.stdout)
                self.assertIn(b"stderr evidence", process.stdout)
                result, _ = self.run_with_calls([ProcessResult(0, b"")], ProcessResult(process.returncode, process.stdout + process.stderr))
                self.assertEqual(result["tests_run"], 1)
                self.assertEqual(result["status"], "succeeded" if expected_exit == 0 else "failed")

    def test_early_process_exit_has_no_structured_test_count(self):
        import app.execution.docker as docker_module

        self.assertTrue(hasattr(docker_module, "TEST_RUNNER"), "fixed isolated unittest runner is missing")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "test_example.py").write_text("import os\nos._exit(0)\n", encoding="utf-8")
            arguments = json.dumps({"start_directory": ".", "pattern": "test_example.py"})
            process = subprocess.run([sys.executable, "-I", "-S", "-B", "-c", docker_module.TEST_RUNNER, arguments], cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=5)
        result, _ = self.run_with_calls([ProcessResult(0, b"")], ProcessResult(process.returncode, process.stdout))
        self.assertIsNone(result.get("tests_run"))

    def test_runner_reports_zero_tests_and_fails_system_exit_during_discovery(self):
        from app.execution.docker import TEST_RUNNER

        for source, expected_count, expected_exit in ((None, 0, 0), ("raise SystemExit(0)\n", 1, 1)):
            with self.subTest(source=source), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                if source is not None:
                    (root / "test_example.py").write_text(source, encoding="utf-8")
                arguments = json.dumps({"start_directory": ".", "pattern": "test_example.py"})
                process = subprocess.run([sys.executable, "-I", "-S", "-B", "-c", TEST_RUNNER, arguments], cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=5)
                result, _ = self.run_with_calls([ProcessResult(0, b"")], ProcessResult(process.returncode, process.stdout))
                self.assertEqual(process.returncode, expected_exit, process.stdout)
                self.assertEqual(result["tests_run"], expected_count)
                self.assertEqual(result["status"], "succeeded" if expected_exit == 0 else "failed")

    def test_malformed_duplicate_or_nonfinal_test_result_is_not_accepted(self):
        valid = b'CODEATLAS_TEST_RESULT={"tests_run":1}\n'
        for output in (b"CODEATLAS_TEST_RESULT=invalid\n", valid + valid, valid + b"later output\n", b'CODEATLAS_TEST_RESULT={"tests_run":1,"other":true}\n'):
            with self.subTest(output=output):
                result, _ = self.run_with_calls([ProcessResult(0, b"")], ProcessResult(0, output))
                self.assertIsNone(result["tests_run"])

    def test_interrupted_output_never_grants_a_test_count(self):
        output = b'CODEATLAS_TEST_RESULT={"tests_run":1}\n'
        result, _ = self.run_with_calls([ProcessResult(0, b"")], ProcessResult(-1, output, "output_limit"))
        self.assertEqual(result["status"], "failed")
        self.assertIsNone(result["tests_run"])


if __name__ == "__main__":
    unittest.main()
