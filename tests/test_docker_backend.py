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

from app.execution.docker import BOOTSTRAP, CONTROL_OUTPUT_BYTES, PROBE_CHECKS, RUNTIME_PROBE, RUNTIME_RESULT_PREFIX, DockerBackend
from app.execution.backend import ExecutionContext, execution_context
from app.execution.process import ProcessResult
from app.execution.snapshot import capture_snapshot


IMAGE = "sha256:" + "a" * 64
CONTAINER_ID = "c" * 64
CONTAINER_NAME = "codeatlas-" + "c" * 32
PROBE = {"python_version": "3.14.10", "checks": dict.fromkeys(PROBE_CHECKS, True)}
RUNTIME_RECEIPT = RUNTIME_RESULT_PREFIX + json.dumps(PROBE).encode() + b"\n"


class DockerBackendTests(unittest.TestCase):
    def test_cancelled_before_launch_has_confirmed_no_container_effect(self):
        backend = DockerBackend(IMAGE, executable=sys.executable)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "sample.py").write_text("pass")
            snapshot = capture_snapshot(root, ["sample.py"])
            with patch.object(DockerBackend, "_call") as call:
                result = backend.run_tests(snapshot, {"paths": ["sample.py"]}, cancelled=lambda: True)
        self.assertEqual(result["status"], "cancelled")
        self.assertIs(result.get("cleanup_confirmed"), True)
        call.assert_not_called()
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
    def inspected_container():
        return {
            "Id": CONTAINER_ID,
            "Name": "/" + CONTAINER_NAME,
            "Image": IMAGE,
            "State": {"Status": "created", "Running": False, "OOMKilled": False, "ExitCode": 0, "Error": ""},
            "Config": {
                "Image": IMAGE, "User": "65534:65534", "WorkingDir": "/workspace",
                "Entrypoint": ["/usr/local/bin/python3"],
                "Cmd": ["-I", "-S", "-B", "-c", BOOTSTRAP, '{"paths": ["tests"], "pattern": "test*.py", "start_directory": "tests"}'],
                "Volumes": None, "OpenStdin": True, "Tty": False, "Healthcheck": {"Test": ["NONE"]},
            },
            "HostConfig": {
                "NetworkMode": "none", "Privileged": False, "CapDrop": ["ALL"], "CapAdd": None,
                "ReadonlyRootfs": True, "SecurityOpt": ["no-new-privileges=true"],
                "Memory": 268435456, "MemorySwap": 268435456, "NanoCpus": 1000000000,
                "PidsLimit": 64, "IpcMode": "private", "CgroupnsMode": "private",
                "PidMode": "", "UTSMode": "", "UsernsMode": "", "Init": True,
                "RestartPolicy": {"Name": "no", "MaximumRetryCount": 0},
                "LogConfig": {"Type": "none", "Config": {}}, "ShmSize": 8388608,
                "Binds": None, "Mounts": None, "VolumesFrom": None, "Devices": [],
                "DeviceRequests": None, "PortBindings": {}, "PublishAllPorts": False,
                "Ulimits": [{"Name": "nofile", "Soft": 256, "Hard": 256}, {"Name": "core", "Soft": 0, "Hard": 0}],
                "Tmpfs": {
                    "/workspace": "rw,noexec,nosuid,nodev,size=32m,mode=0700,uid=65534,gid=65534",
                    "/tmp": "rw,noexec,nosuid,nodev,size=16m,mode=0700,uid=65534,gid=65534",
                },
            },
            "Mounts": [], "NetworkSettings": {"Networks": {"none": {}}},
        }

    def test_workload_is_created_and_inspected_before_start_and_receiving_snapshot(self):
        result, calls = self.run_with_calls([ProcessResult(0, b"")])
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual([arguments[0] for arguments, _ in calls], ["info", "image", "version", "create", "container", "start", "container", "container", "rm"])
        self.assertEqual(calls[4][0], ("container", "inspect", CONTAINER_ID))
        self.assertEqual(calls[5][0], ("start", "--attach", "--interactive", CONTAINER_ID))
        self.assertEqual(calls[-1][0], ("rm", "--force", "--volumes", CONTAINER_ID))
        self.assertNotIn("input_bytes", calls[3][1])
        self.assertNotIn("input_bytes", calls[4][1])
        self.assertIn(b"workspace/tests/test_example.py", calls[5][1]["input_bytes"])

    def test_workload_configuration_drift_is_rejected_before_start(self):
        cases = (
            ("Image", "sha256:" + "b" * 64), ("Id", "d" * 64), ("Name", "/unexpected"),
            ("State", {"Status": "running", "Running": True}),
            ("Config.User", "0:0"), ("Config.WorkingDir", "/"), ("Config.Image", "python:latest"),
            ("Config.Entrypoint", ["/bin/sh"]), ("Config.Cmd", ["-c", "unapproved"]),
            ("Config.Volumes", {"/host": {}}), ("Config.OpenStdin", False), ("Config.Tty", True),
            ("Config.Healthcheck", {"Test": ["CMD", "/bin/sh", "-c", "unapproved"]}),
            ("HostConfig.NetworkMode", "bridge"), ("HostConfig.Privileged", True),
            ("HostConfig.CapDrop", []), ("HostConfig.CapAdd", ["SYS_ADMIN"]),
            ("HostConfig.ReadonlyRootfs", False), ("HostConfig.SecurityOpt", []),
            ("HostConfig.SecurityOpt", ["no-new-privileges=true", "seccomp=unconfined"]),
            ("HostConfig.Memory", 0), ("HostConfig.MemorySwap", -1), ("HostConfig.NanoCpus", 0),
            ("HostConfig.PidsLimit", -1), ("HostConfig.IpcMode", "host"),
            ("HostConfig.CgroupnsMode", "host"), ("HostConfig.PidMode", "host"),
            ("HostConfig.UTSMode", "host"), ("HostConfig.UsernsMode", "host"),
            ("HostConfig.Init", False), ("HostConfig.RestartPolicy", {"Name": "always"}),
            ("HostConfig.LogConfig", {"Type": "json-file"}), ("HostConfig.ShmSize", 67108864),
            ("HostConfig.Binds", ["/:/host:ro"]), ("HostConfig.Mounts", [{"Type": "bind", "Target": "/host", "Source": "/"}]),
            ("HostConfig.VolumesFrom", ["other"]), ("HostConfig.Devices", [{"PathOnHost": "/dev/sda"}]),
            ("HostConfig.DeviceRequests", [{"Count": -1}]), ("HostConfig.PortBindings", {"80/tcp": [{"HostPort": "8080"}]}),
            ("HostConfig.PublishAllPorts", True), ("HostConfig.Ulimits", []),
            ("HostConfig.Tmpfs", {"/workspace": "rw,size=32m", "/tmp": "rw,size=16m"}),
            ("Mounts", [{"Type": "bind", "Source": "/", "Destination": "/host", "RW": False}]),
            ("NetworkSettings.Networks", {"none": {}, "bridge": {}}),
        )
        for path, value in cases:
            inspected = self.inspected_container()
            target = inspected
            keys = path.split(".")
            for key in keys[:-1]:
                target = target[key]
            target[keys[-1]] = value
            with self.subTest(field=path, value=value):
                result, calls = self.run_with_calls([ProcessResult(0, b"")], inspection=self.response([inspected]))
                self.assertEqual(result["status"], "unavailable")
                self.assertEqual(result["error"]["code"], "container_isolation_unverified")
                self.assertFalse(any(arguments[0] == "start" for arguments, _ in calls))
                self.assertEqual(calls[-1][0][:3], ("rm", "--force", "--volumes"))
                self.assertTrue(result["cleanup_confirmed"])

    def test_failed_or_malformed_inspection_is_cleaned_without_start(self):
        for inspection in (ProcessResult(1, b"inspect failed"), ProcessResult(0, b"not json"), self.response([]), self.response([{}]), self.response([self.inspected_container(), self.inspected_container()]), self.response([None])):
            with self.subTest(inspection=inspection):
                result, calls = self.run_with_calls([ProcessResult(0, b"")], inspection=inspection)
                self.assertEqual(result["status"], "unavailable")
                self.assertFalse(any(arguments[0] == "start" for arguments, _ in calls))
                self.assertTrue(result["cleanup_confirmed"])

    def test_inspection_accepts_omitted_empty_mounts_and_reordered_ulimits(self):
        inspected = self.inspected_container()
        del inspected["HostConfig"]["Mounts"]
        inspected["HostConfig"]["Ulimits"].reverse()
        command = inspected["Config"]["Cmd"]
        self.assertTrue(self.backend()._verified_container(json.dumps([inspected]).encode(), CONTAINER_ID, CONTAINER_NAME, command))

    def test_prestart_inspection_preserves_inherited_oci_labels(self):
        inspected = self.inspected_container()
        labels = {"codeatlas.managed-by": "codeatlas", "codeatlas.owner": "d" * 64, "codeatlas.operation": "operation", "codeatlas.session": "session"}
        inspected["Config"]["Labels"] = {**labels, "org.opencontainers.image.title": "trusted runtime"}
        self.assertTrue(self.backend()._verified_container(json.dumps([inspected]).encode(), CONTAINER_ID, CONTAINER_NAME, inspected["Config"]["Cmd"], labels))
        inspected["Config"]["Labels"]["codeatlas.owner"] = "e" * 64
        self.assertFalse(self.backend()._verified_container(json.dumps([inspected]).encode(), CONTAINER_ID, CONTAINER_NAME, inspected["Config"]["Cmd"], labels))

    def test_create_and_inspect_interruption_prevents_start_and_preserves_cleanup(self):
        for phase in ("creation", "inspection"):
            for reason, status in (("cancelled", "cancelled"), ("timeout", "failed")):
                with self.subTest(phase=phase, reason=reason):
                    result, calls = self.run_with_calls([ProcessResult(0, b"")], **{phase: ProcessResult(-1, b"partial", reason)})
                    self.assertEqual(result["status"], "unknown" if phase == "creation" else status)
                    self.assertEqual(result["error"]["code"], "cleanup_unconfirmed" if phase == "creation" else reason)
                    self.assertFalse(any(arguments[0] == "start" for arguments, _ in calls))
                    self.assertEqual(result["cleanup_confirmed"], phase != "creation")

    def test_inspection_rejection_with_unconfirmed_cleanup_remains_unknown(self):
        result, calls = self.run_with_calls([ProcessResult(1, b"cannot remove"), ProcessResult(0, b"still-present")], inspection=self.response([{}]))
        self.assertEqual(result["status"], "unknown")
        self.assertFalse(result["cleanup_confirmed"])
        self.assertEqual(result["error"]["code"], "cleanup_unconfirmed")
        self.assertFalse(any(arguments[0] == "start" for arguments, _ in calls))

    def test_failed_or_invalid_creation_absence_remains_unknown_without_fixed_id(self):
        for creation in (ProcessResult(125, b"create rejected"), ProcessResult(1, b"EOF"), ProcessResult(0, b""), ProcessResult(0, b"short-id"), ProcessResult(0, (CONTAINER_ID + "\nextra").encode())):
            with self.subTest(creation=creation):
                result, calls = self.run_with_calls([ProcessResult(0, b"")], creation=creation)
                self.assertEqual(result["status"], "unknown")
                self.assertFalse(result["cleanup_confirmed"])
                self.assertFalse(any(arguments[0] in {"start", "rm"} for arguments, _ in calls))
                self.assertEqual(result["diagnosis"]["category"], "cleanup_unconfirmed")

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
            backend.validate_workspace(Path(sys.executable).resolve(strict=True).parent)
        self.assertEqual(backend.identity()["executable"], str(Path(sys.executable).resolve()))

    def test_windows_interop_preserves_config_endpoint_and_argument_boundaries(self):
        backend = self.backend()
        arguments = ("create", "--label", "key=two words", "-c", 'print("quoted")\nprint(2)')
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(DockerBackend, "_windows_interop", return_value=True), patch(
                "app.execution.docker.run_bounded_process",
                side_effect=[ProcessResult(0, b"C:\\isolated config\n"), ProcessResult(0, b"created")],
            ) as run:
                result = backend._call(directory, *arguments)
        self.assertEqual(result.output, b"created")
        command = run.call_args_list[1].args[0]
        self.assertEqual(command, [backend.executable, "--config", "C:\\isolated config", "--host", "npipe:////./pipe/docker_engine", *arguments])
        self.assertNotIn("DOCKER_CONTEXT", run.call_args.kwargs["environment"])
        self.assertNotIn("DOCKER_CONFIG", run.call_args.kwargs["environment"])

    def test_windows_interop_path_failure_never_launches_docker(self):
        backend = self.backend()
        for conversion in (ProcessResult(1, b"failed"), ProcessResult(None, b"", "timeout"), ProcessResult(0, b"relative/path"), ProcessResult(0, b"\\xff")):
            with self.subTest(conversion=conversion), tempfile.TemporaryDirectory() as directory:
                with patch.object(DockerBackend, "_windows_interop", return_value=True), patch(
                    "app.execution.docker.run_bounded_process", return_value=conversion,
                ) as run:
                    result = backend._call(directory, "info")
                self.assertTrue(result.reason is not None or result.returncode != 0)
                run.assert_called_once()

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

    def run_with_calls(self, cleanup_responses, execution=None, *, probe_responses=None, cancelled=None, deadline=None, creation=None, inspection=None, state=None, runtime_receipt=True, backend=None):
        info, image = self.ready_responses()
        calls = []
        responses = list(probe_responses) if probe_responses is not None else [self.response(info), self.response([image])]
        cleanup_responses = list(cleanup_responses)
        labels = {}
        inspections = 0
        started = False
        removed = False
        workload = execution or ProcessResult(0, b"OK\n")

        def call(backend, config, *arguments, **options):
            nonlocal inspections, started, removed
            calls.append((arguments, deepcopy(options)))
            import app.execution.docker as docker_module
            docker_module._DOCKER_METRICS.get()["docker_commands"] += 1
            if arguments[0] == "create":
                labels.update(dict(arguments[index + 1].split("=", 1) for index, item in enumerate(arguments) if item == "--label"))
                return creation if creation is not None else ProcessResult(0, CONTAINER_ID.encode())
            if arguments[0] == "version":
                return ProcessResult(0, b'{"Version":"29.0.1"}')
            if arguments[:2] == ("container", "inspect"):
                inspections += 1
                if creation is not None and (creation.reason is not None or creation.returncode != 0 or creation.output.strip() != CONTAINER_ID.encode()):
                    return ProcessResult(1, b"not found")
                if removed:
                    return ProcessResult(1, b"not found")
                if inspections == 1 and inspection is not None:
                    return inspection
                inspected = self.inspected_container()
                inspected["Config"]["Labels"] = dict(labels)
                if started:
                    inspected["State"] = state or {"Status": "running" if workload.reason else "exited", "Running": bool(workload.reason), "OOMKilled": False, "ExitCode": workload.returncode if workload.returncode is not None and 0 <= workload.returncode <= 255 else 0, "Error": ""}
                return self.response([inspected])
            if arguments[0] in {"run", "start"}:
                started = True
                content = workload.output
                if runtime_receipt and not content.startswith(RUNTIME_RESULT_PREFIX):
                    content = RUNTIME_RECEIPT + content
                return ProcessResult(workload.returncode, content, workload.reason)
            if arguments[0] == "rm":
                response = cleanup_responses.pop(0)
                removed = response.reason is None and response.returncode == 0 or len(cleanup_responses) > 0
                return response
            if arguments[:2] == ("container", "ls"):
                return cleanup_responses.pop(0) if cleanup_responses and removed else ProcessResult(0, b"")
            return responses.pop(0)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "tests").mkdir()
            (root / "tests" / "test_example.py").write_text("fixture", encoding="utf-8")
            snapshot = capture_snapshot(root, ["tests"])
            with patch.object(DockerBackend, "_call", new=call), patch("app.execution.docker.uuid4", return_value=SimpleNamespace(hex="c" * 32)):
                result = (backend or self.backend()).run_tests(snapshot, {"paths": ["tests"], "start_directory": "tests", "pattern": "test*.py"}, cancelled=cancelled, deadline=deadline)
        return result, calls

    @patch("app.execution.docker.time.monotonic", return_value=12340.0)
    def test_run_probes_preserve_cancellation_and_deadline(self, monotonic):
        def cancelled():
            return False
        deadline = 12345.0
        result, calls = self.run_with_calls([ProcessResult(0, b"")], cancelled=cancelled, deadline=deadline)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(calls[0][0][0], "info")
        self.assertEqual(calls[1][0][:2], ("image", "inspect"))
        for arguments, options in calls[:6]:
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
                    self.assertIs(result["cleanup_confirmed"], True)

    def test_success_requires_cleanup_and_sends_only_captured_tar(self):
        result, calls = self.run_with_calls([ProcessResult(0, b"")])
        self.assertEqual(result["status"], "succeeded")
        self.assertTrue(result["cleanup_confirmed"])
        execution, options = calls[5]
        self.assertEqual(execution[0], "start")
        self.assertIn(b"workspace/tests/test_example.py", options["input_bytes"])
        self.assertEqual(calls[-1][0][:3], ("rm", "--force", "--volumes"))

    def test_unconfirmed_cleanup_never_reports_success_or_safe_failure(self):
        for execution in (ProcessResult(0, b"OK"), ProcessResult(-1, b"partial", "cancelled")):
            result, calls = self.run_with_calls([ProcessResult(1, b"error"), ProcessResult(0, b"container-id\n")], execution)
            self.assertEqual(result["status"], "unknown")
            self.assertFalse(result["cleanup_confirmed"])
            self.assertEqual(result["error"]["code"], "cleanup_unconfirmed")
            self.assertEqual(calls[-1][0][:3], ("container", "ls", "--all"))
            self.assertEqual(calls[-1][0][-1], "id=" + CONTAINER_ID)

    def test_absence_probe_confirms_cleanup_after_missing_container(self):
        result, _ = self.run_with_calls([ProcessResult(1, b"not found"), ProcessResult(0, b"")], ProcessResult(125, b"run rejected"))
        self.assertEqual(result["status"], "failed")
        self.assertTrue(result["cleanup_confirmed"])
        self.assertEqual(result["exit_code"], 125)

    def test_full_id_absence_confirms_cleanup_after_attach_interruption(self):
        for reason in ("cancelled", "timeout", "output_limit", "spawn_failed", "read_failed"):
            with self.subTest(reason=reason):
                result, _ = self.run_with_calls([ProcessResult(1, b"not found"), ProcessResult(0, b"")], ProcessResult(-1, b"partial", reason))
                self.assertEqual(result["status"], "cancelled" if reason == "cancelled" else "unknown" if reason in {"spawn_failed", "read_failed"} else "failed")
                self.assertTrue(result["cleanup_confirmed"])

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
        probe = "print(" + repr(json.dumps(PROBE)) + "); raise SystemExit(0)"
        bootstrap = BOOTSTRAP.replace("root=pathlib.Path('/workspace')", "root=pathlib.Path.cwd()").replace(repr(RUNTIME_PROBE), repr(probe))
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

    def test_inline_probe_is_first_and_rejects_failure_before_reading_snapshot(self):
        failed = {**PROBE, "checks": {**PROBE["checks"], "network_none": False}}
        probe = "print(" + repr(json.dumps(failed)) + "); raise SystemExit(1)"
        bootstrap = BOOTSTRAP.replace(repr(RUNTIME_PROBE), repr(probe)).replace("payload=sys.stdin.buffer.read(20*1024*1024+1)", "raise AssertionError('snapshot must not be read')")
        process = subprocess.run([sys.executable, "-I", "-S", "-B", "-c", bootstrap, "{}"], input=b"untrusted snapshot", stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5)
        self.assertEqual(process.returncode, 125)
        self.assertTrue(process.stdout.startswith(RUNTIME_RESULT_PREFIX))
        self.assertEqual(process.stderr, b"")
        self.assertLess(BOOTSTRAP.index("exec("), BOOTSTRAP.index("payload=sys.stdin.buffer.read"))

    def test_only_valid_first_line_runtime_receipt_grants_execution_evidence(self):
        for content in (b"OK\n" + RUNTIME_RECEIPT, RUNTIME_RESULT_PREFIX + b"invalid\n", RUNTIME_RESULT_PREFIX + json.dumps({**PROBE, "checks": {**PROBE["checks"], "seccomp": 1}}).encode() + b"\n", b"CODEATLAS_TEST_RESULT={\"tests_run\":1}\n"):
            with self.subTest(content=content):
                result, _ = self.run_with_calls([ProcessResult(0, b"")], ProcessResult(0, content), runtime_receipt=False)
                self.assertEqual(result["status"], "unavailable")
                self.assertEqual(result["error"]["code"], "runtime_isolation_unverified")
                self.assertIsNone(result["tests_run"])

    def test_control_receipt_has_separate_budget_and_metrics_count_one_container(self):
        backend = DockerBackend(IMAGE, executable=sys.executable, max_output_bytes=64)
        result, calls = self.run_with_calls([ProcessResult(0, b"")], ProcessResult(0, b"x" * 64), backend=backend)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["output"], "x" * 64)
        self.assertEqual(calls[5][1]["max_output_bytes"], 64 + CONTROL_OUTPUT_BYTES)
        self.assertEqual(result["metrics"]["containers_created"], 1)
        self.assertEqual(result["metrics"]["docker_commands"], 9)
        self.assertGreater(result["metrics"]["snapshot_bytes"], 0)
        self.assertEqual(sum(arguments[0] == "create" for arguments, _ in calls), 1)
        self.assertFalse(any(arguments[0] == "run" for arguments, _ in calls))
        over, _ = self.run_with_calls([ProcessResult(0, b"")], ProcessResult(0, b"x" * 65), backend=backend)
        self.assertEqual(over["error"]["code"], "output_limit")
        self.assertEqual(len(over["output"]), 64)

    def test_latest_exit_state_distinguishes_oom_and_backend_disconnect(self):
        for oom, status, category, code in ((True, "failed", "oom", 137), (False, "failed", "test_failed", 137), (False, "unknown", "backend_disconnected", 0)):
            state = {"Status": "exited", "ExitCode": code, "OOMKilled": oom, "Error": "secret daemon diagnostic"}
            with self.subTest(oom=oom, code=code):
                result, _ = self.run_with_calls([ProcessResult(0, b"")], ProcessResult(137, b"failure"), state=state)
                self.assertEqual(result["status"], status)
                self.assertEqual(result["diagnosis"]["category"], category)
                self.assertEqual(result["diagnosis"]["oom_killed"], oom)
                self.assertIs(result["diagnosis"]["state_error"], True)
                self.assertNotIn("secret daemon diagnostic", json.dumps(result))

    @patch("app.execution.docker.time.monotonic", return_value=12346.0)
    def test_timeout_and_cancel_take_priority_over_exit_zero_with_independent_cleanup_budget(self, monotonic):
        state = {"Status": "exited", "ExitCode": 0, "OOMKilled": False, "Error": ""}
        for reason in ("timeout", "cancelled"):
            with self.subTest(reason=reason):
                result, calls = self.run_with_calls([ProcessResult(0, b"")], ProcessResult(0, b"done", reason), state=state, cancelled=lambda: False, deadline=12345.0)
                self.assertEqual(result["error"]["code"], reason)
                self.assertIsNone(result["tests_run"])
                self.assertTrue(result["cleanup_confirmed"])
                for arguments, options in calls[6:]:
                    self.assertNotIn("cancelled", options)
                    self.assertGreater(options["deadline"], 12345.0)
                self.assertLess(calls[6][1]["deadline"], calls[-1][1]["deadline"])
                self.assertEqual(len({options["deadline"] for _, options in calls[7:]}), 1)

    def test_creation_resource_is_registered_before_create_and_id_persisted(self):
        recorded = []
        context = ExecutionContext("d" * 64, "operation-one", "session-one", lambda resource: recorded.append(deepcopy(resource)))
        with execution_context(context):
            result, calls = self.run_with_calls([ProcessResult(0, b"")])
        self.assertEqual(result["status"], "succeeded")
        self.assertIsNone(recorded[0]["container_id"])
        self.assertEqual(recorded[1]["container_id"], CONTAINER_ID)
        self.assertEqual(recorded[0]["labels"], recorded[1]["labels"])
        self.assertEqual(recorded[0]["labels"]["codeatlas.owner"], "d" * 64)
        creation = calls[3][0]
        self.assertIn("codeatlas.operation=operation-one", creation)
        self.assertIn("codeatlas.session=session-one", creation)


if __name__ == "__main__":
    unittest.main()
