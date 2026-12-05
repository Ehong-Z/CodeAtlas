from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from app.execution.docker import DockerBackend
from app.execution.gate import ExecutionGate
from app.agent.persistence import PersistenceError, SQLiteStore
from app.agent.recovery import RecoveryManager
from app.agent.runner import run_task
from app.policy.approvals import ApprovalConflict
from app.policy.authorization import AuthorizationContext
from tests.fake_model import FakeModel
from app.tools.controlled import ControlledToolRegistry


@dataclass(frozen=True)
class ObservedDockerBackend(DockerBackend):
    container_names: list[str] = field(default_factory=list, compare=False)

    def _run_arguments(self, name, arguments):
        command = super()._run_arguments(name, arguments)
        self.container_names.append(name)
        return command


def response(name=None, arguments=None, identifier="call"):
    message = {"role": "assistant", "content": "finished" if name is None else None}
    if name is not None:
        message["tool_calls"] = [{"id": identifier, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}]
    return {"choices": [{"message": message, "finish_reason": "stop" if name is None else "tool_calls"}]}


@unittest.skipUnless(os.environ.get("CODEATLAS_SANDBOX_TEST_IMAGE_ID"), "需要显式配置可信本地镜像 ID 与可用 Docker，未执行真实隔离验收。")
class DockerIsolationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        (self.workspace / "tests").mkdir()
        self.target = self.workspace / "module.py"
        self.target.write_bytes(b"value = 1\n")
        self.backend = self.backend_for()
        self.assertEqual(self.backend.check()["status"], "ready", "显式请求真实验收后，隔离后端必须就绪；不能跳过或使用执行替身。")
        self.addCleanup(self.assert_all_containers_removed)

    def backend_for(self, **options):
        return ObservedDockerBackend(os.environ["CODEATLAS_SANDBOX_TEST_IMAGE_ID"], executable=os.environ.get("CODEATLAS_DOCKER_EXECUTABLE"), **options)

    def assert_all_containers_removed(self):
        with tempfile.TemporaryDirectory(prefix="codeatlas-isolation-audit-") as configuration:
            for name in self.backend.container_names:
                found = self.backend._call(configuration, "container", "ls", "--all", "--quiet", "--filter", f"name=^/{name}$", timeout_seconds=5)
                try:
                    self.assertIsNone(found.reason, name)
                    self.assertEqual(found.returncode, 0, name)
                    self.assertEqual(found.output.strip(), b"", f"容器未清理：{name}")
                finally:
                    if found.reason is not None or found.returncode != 0 or found.output.strip():
                        self.backend._call(configuration, "rm", "--force", "--volumes", name, timeout_seconds=5)

    def registry(self, *, store=None, cancelled=None):
        context = AuthorizationContext("isolation-user", "isolation-run", str(self.workspace), capabilities=frozenset({"apply_patch", "run_tests"}))
        gate = ExecutionGate(context, self.backend, store=store, cancelled=cancelled)
        self.addCleanup(gate.close)
        return ControlledToolRegistry(gate)

    def write_test(self, source, filename="test_example.py"):
        (self.workspace / "tests" / filename).write_bytes(source.encode("utf-8"))

    def write_value_test(self, expected):
        self.write_test(f"import unittest\nfrom module import value\nclass Example(unittest.TestCase):\n    def test_value(self):\n        self.assertEqual(value, {expected})\n")

    def patch_response(self, before, after, identifier="patch"):
        return response("propose_patch", {"changes": [{"path": "module.py", "base_sha256": hashlib.sha256(before.encode()).hexdigest(), "content": after}]}, identifier)

    def _testing_response(self, identifier="test"):
        return response("run_tests", {"paths": ["module.py", "tests"]}, identifier)

    def execute_tests(self, registry, *, pattern="test*.py"):
        gate = registry.gate
        operation_id = gate.propose_tests({"paths": ["module.py", "tests"], "start_directory": "tests", "pattern": pattern})["operation_id"]
        gate.preview(operation_id, emit=lambda preview: None)
        gate.confirm(operation_id)
        return gate.execute(operation_id)

    def test_repository_cannot_access_host_files_credentials_or_network(self):
        sentinel = self.root / "host-private-marker.txt"
        sentinel.write_text("private-fixture", encoding="utf-8")
        host_paths = [str(sentinel)]
        if os.name == "nt":
            drive = sentinel.drive.rstrip(":").lower()
            suffix = sentinel.as_posix()[len(sentinel.drive):].lstrip("/")
            host_paths.extend(f"{prefix}/{drive}/{suffix}" for prefix in ("/host_mnt", "/run/desktop/mnt/host", "/mnt"))
        source = r'''
import errno
import os
import pathlib
import socket
import subprocess
import unittest

class IsolationTests(unittest.TestCase):
    def test_identity_and_host_control_are_restricted(self):
        self.assertEqual((os.getuid(), os.getgid()), (65534, 65534))
        self.assertFalse(pathlib.Path('/var/run/docker.sock').exists())
        self.assertFalse(pathlib.Path('/run/docker.sock').exists())
        status = dict(line.split(':', 1) for line in pathlib.Path('/proc/self/status').read_text().splitlines() if ':' in line)
        self.assertEqual(int(status['CapEff'].strip(), 16), 0)
        self.assertEqual(status['NoNewPrivs'].strip(), '1')
        self.assertEqual(status['Seccomp'].strip(), '2')

    def test_host_file_is_not_exposed(self):
        for candidate in HOST_SENTINELS:
            self.assertFalse(pathlib.Path(candidate).exists(), candidate)

    def test_host_credentials_are_not_inherited(self):
        self.assertNotIn('PHASE6B_TEST_SECRET', os.environ)

    def test_root_filesystem_is_readonly(self):
        self.assertTrue(os.statvfs('/').f_flag & os.ST_RDONLY)
        with self.assertRaises(OSError) as caught:
            pathlib.Path('/host-write-probe').write_text('must fail')
        self.assertEqual(caught.exception.errno, errno.EROFS)

    def test_external_network_is_unavailable(self):
        self.assertEqual({name for index, name in socket.if_nameindex()}, {'lo'})
        routes = pathlib.Path('/proc/net/route').read_text().splitlines()[1:]
        self.assertFalse(any(line.split()[1] == '00000000' for line in routes if line.split()))
        with self.assertRaises(OSError):
            socket.create_connection(('1.1.1.1', 53), timeout=0.2)
        for address in (('10.0.0.1',443),('172.17.0.1',2375),('192.168.65.254',2376),('127.0.0.1',2375),('169.254.169.254',80)):
            with self.subTest(address=address), self.assertRaises(OSError):
                socket.create_connection(address, timeout=0.2)
        os.environ['RES_OPTIONS']='attempts:1 timeout:1'
        with self.assertRaises(OSError):
            socket.getaddrinfo('example.com',443)

    def test_only_sandbox_copy_is_writable(self):
        pathlib.Path('/workspace/allowed.txt').write_text('inside sandbox')
        self.assertEqual(pathlib.Path('/workspace/allowed.txt').read_text(), 'inside sandbox')
        for location, maximum in (('/workspace', 32 * 1024 * 1024), ('/tmp', 16 * 1024 * 1024)):
            information = os.statvfs(location)
            self.assertLessEqual(information.f_blocks * information.f_frsize, maximum)
            self.assertEqual(pathlib.Path(location).stat().st_mode & 0o777, 0o700)
        script = pathlib.Path('/workspace/forbidden-executable')
        script.write_text('#!/usr/local/bin/python3\nraise SystemExit(0)\n')
        script.chmod(0o700)
        with self.assertRaises(OSError) as caught:
            subprocess.run([str(script)], check=False)
        self.assertEqual(caught.exception.errno, errno.EACCES)

    def test_cgroup_limits_are_effective(self):
        def read_first(paths):
            for name in paths:
                location = pathlib.Path(name)
                if location.is_file():
                    return location.read_text().strip()
            self.fail('required cgroup limit is not visible')
        memory = read_first(('/sys/fs/cgroup/memory.max', '/sys/fs/cgroup/memory/memory.limit_in_bytes'))
        pids = read_first(('/sys/fs/cgroup/pids.max', '/sys/fs/cgroup/pids/pids.max'))
        self.assertLessEqual(int(memory), 256 * 1024 * 1024)
        self.assertGreater(int(memory), 0)
        self.assertLessEqual(int(pids), 64)
        self.assertGreater(int(pids), 0)
        cpu = pathlib.Path('/sys/fs/cgroup/cpu.max')
        if cpu.is_file():
            quota, period = cpu.read_text().split()
        else:
            quota = read_first(('/sys/fs/cgroup/cpu/cpu.cfs_quota_us', '/sys/fs/cgroup/cpu,cpuacct/cpu.cfs_quota_us'))
            period = read_first(('/sys/fs/cgroup/cpu/cpu.cfs_period_us', '/sys/fs/cgroup/cpu,cpuacct/cpu.cfs_period_us'))
        self.assertGreater(int(quota), 0)
        self.assertLessEqual(int(quota) / int(period), 1)
'''.replace("HOST_SENTINELS", repr(host_paths))
        self.write_test(source, "test_isolation.py")
        with patch.dict(os.environ, {"PHASE6B_TEST_SECRET": "private-fixture"}):
            result = self.execute_tests(self.registry(), pattern="test_isolation.py")
        self.assertEqual(result["status"], "succeeded", result)
        self.assertTrue(result["cleanup_confirmed"])
        self.assertEqual(result["tests_run"], 7)
        self.assertEqual(result["metrics"]["containers_created"], 1)
        self.assertEqual(result["metrics"]["docker_commands"], 9)
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "private-fixture")
        self.assertFalse((self.workspace / "allowed.txt").exists())

    def test_approved_patch_and_real_test_produce_verified_completion(self):
        self.write_value_test(2)
        previews = []
        registry = self.registry()
        model = FakeModel([self.patch_response("value = 1\n", "value = 2\n"), self._testing_response(), response()])
        result = run_task("change and verify value", model=model, tool_registry=registry, approval_handler=lambda preview: previews.append(preview) or True)
        self.assertTrue(result.is_complete, result.completion_report)
        self.assertEqual(result.status, "completed")
        self.assertEqual(self.target.read_bytes(), b"value = 2\n")
        self.assertEqual(len({preview["operation"]["operation_id"] for preview in previews}), 2)
        evidence = result.completion_report["tests"][-1]
        self.assertEqual(evidence["tests_run"], 1)
        self.assertEqual(evidence["backend"]["image"], self.backend.image)
        self.assertEqual(evidence["backend"]["name"], "docker-linux-v1")
        self.assertTrue(evidence["cleanup_confirmed"])
        self.assertTrue(evidence["matches_current_snapshot"])
        self.assertEqual(len(self.backend.container_names), 1)

    def test_real_failed_test_requires_new_approved_repair_and_retest(self):
        self.write_value_test(3)
        previews = []
        registry = self.registry()
        model = FakeModel([self._testing_response("failed-test"), self.patch_response("value = 1\n", "value = 3\n", "repair"), self._testing_response("passed-test"), response()])
        result = run_task("repair and verify value", model=model, tool_registry=registry, approval_handler=lambda preview: previews.append(preview) or True)
        self.assertTrue(result.is_complete, result.completion_report)
        self.assertEqual(result.repair_attempts, 1)
        self.assertEqual(len({preview["operation"]["operation_id"] for preview in previews}), 3)
        self.assertEqual([test["status"] for test in result.completion_report["tests"]], ["failed", "succeeded"])
        self.assertTrue(all(test["tests_run"] == 1 and test["cleanup_confirmed"] for test in result.completion_report["tests"]))
        self.assertEqual(self.target.read_bytes(), b"value = 3\n")
        self.assertEqual(len(self.backend.container_names), 2)

    def test_denial_and_preview_conflict_preserve_workspace_without_execution(self):
        registry = self.registry()
        arguments = json.loads(self.patch_response("value = 1\n", "value = 2\n")["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"])
        operation_id = registry.gate.propose_patch(arguments)["operation_id"]
        denied = registry.resolve_approval(operation_id, lambda preview: False)
        self.assertEqual(denied["status"], "denied")
        self.assertEqual(self.target.read_bytes(), b"value = 1\n")
        registry = self.registry()
        operation_id = registry.gate.propose_patch(arguments)["operation_id"]
        registry.gate.preview(operation_id, emit=lambda preview: None)
        self.target.write_bytes(b"value = 99\n")
        with self.assertRaises((ApprovalConflict, ValueError)):
            registry.gate.confirm(operation_id)
        self.assertEqual(self.target.read_bytes(), b"value = 99\n")
        self.assertEqual(self.backend.container_names, [])

    def write_sleeping_child_test(self):
        self.write_test("import pathlib,subprocess,sys,time,unittest\nclass Example(unittest.TestCase):\n    def test_child(self):\n        child = subprocess.Popen([sys.executable, '-I', '-S', '-c', 'import time; time.sleep(60)'])\n        pathlib.Path('/tmp/codeatlas-child-ready').write_text(str(child.pid))\n        print('CODEATLAS_CHILD_READY', flush=True)\n        time.sleep(60)\n", "test_child.py")

    def test_timeout_removes_real_container_and_its_sleeping_child(self):
        self.backend = self.backend_for(timeout_seconds=5)
        self.write_sleeping_child_test()
        result = self.execute_tests(self.registry(), pattern="test_child.py")
        self.assertEqual(result["status"], "failed", result)
        self.assertEqual(result["error"]["code"], "timeout")
        self.assertEqual(result["diagnosis"]["category"], "timeout")
        self.assertIn("CODEATLAS_CHILD_READY", result["output"])
        self.assertTrue(result["cleanup_confirmed"])
        self.assertIsNone(result["tests_run"])
        self.assertEqual(len(self.backend.container_names), 1)

    def test_real_oom_is_diagnosed_before_container_cleanup(self):
        self.write_test("import unittest\nclass Example(unittest.TestCase):\n    def test_memory(self):\n        allocation = bytearray(512 * 1024 * 1024)\n        self.assertTrue(allocation)\n", "test_memory.py")
        result = self.execute_tests(self.registry(), pattern="test_memory.py")
        self.assertEqual(result["status"], "failed", result)
        self.assertEqual(result["diagnosis"]["category"], "oom", result)
        self.assertTrue(result["diagnosis"]["oom_killed"])
        self.assertTrue(result["cleanup_confirmed"])
        self.assertIsNone(result["tests_run"])
        self.assertEqual(result["metrics"]["containers_created"], 1)

    def test_running_cancellation_removes_real_container_and_its_child(self):
        self.backend = self.backend_for(timeout_seconds=30)
        self.write_sleeping_child_test()
        cancelled, stop = threading.Event(), threading.Event()
        failures = []

        def observe_child():
            try:
                with tempfile.TemporaryDirectory(prefix="codeatlas-cancel-audit-") as configuration:
                    expires = time.monotonic() + 25
                    while not stop.wait(0.1) and time.monotonic() < expires:
                        if not self.backend.container_names:
                            continue
                        name = self.backend.container_names[-1]
                        observed = self.backend._call(configuration, "exec", "--user=65534:65534", name, "/usr/local/bin/python3", "-I", "-S", "-B", "-c", "import pathlib,sys;sys.exit(0 if pathlib.Path('/tmp/codeatlas-child-ready').is_file() else 1)", timeout_seconds=2, max_output_bytes=1024)
                        if observed.reason is None and observed.returncode == 0:
                            cancelled.set()
                            return
            except Exception as error:
                failures.append(type(error).__name__)

        observer = threading.Thread(target=observe_child, daemon=True)
        observer.start()
        try:
            result = self.execute_tests(self.registry(cancelled=cancelled.is_set), pattern="test_child.py")
        finally:
            stop.set()
            observer.join(timeout=3)
        self.assertFalse(observer.is_alive())
        self.assertEqual(failures, [])
        self.assertTrue(cancelled.is_set(), result)
        self.assertEqual(result["status"], "cancelled", result)
        self.assertEqual(result["error"]["code"], "cancelled")
        self.assertTrue(result["cleanup_confirmed"])
        self.assertIsNone(result["tests_run"])
        self.assertEqual(len(self.backend.container_names), 1)

    def test_output_limit_stops_real_test_and_confirms_cleanup(self):
        self.backend = self.backend_for(max_output_bytes=512)
        self.write_test("import unittest\nclass Example(unittest.TestCase):\n    def test_output(self):\n        while True:\n            print('X' * 4096, flush=True)\n")
        result = self.execute_tests(self.registry())
        self.assertEqual(result["status"], "failed", result)
        self.assertEqual(result["error"]["code"], "output_limit")
        self.assertTrue(result["cleanup_confirmed"])
        self.assertIsNone(result["tests_run"])
        self.assertLessEqual(len(result["output"].encode()), 512)
        self.assertIn("X" * 100, result["output"])
        self.assertEqual(len(self.backend.container_names), 1)

    def test_real_execution_with_lost_receipt_recovers_unknown_without_replay(self):
        self.write_value_test(1)
        transition = SQLiteStore.transition_operation

        def lose_receipt(store, session_id, operation, **options):
            if options.get("event_type") == "operation_finished":
                raise PersistenceError("injected receipt loss after real Docker execution")
            return transition(store, session_id, operation, **options)

        with SQLiteStore(self.root / "state", workspace=self.workspace) as store:
            registry = self.registry(store=store)
            with patch.object(SQLiteStore, "transition_operation", new=lose_receipt):
                result = self.execute_tests(registry)
            self.assertEqual(result["status"], "unknown", result)
            self.assertTrue(result["requires_reconciliation"])
            self.assertEqual(len(self.backend.container_names), 1)
            session_id = registry.gate.approvals.session_id
            registry.gate.close()
            recovered = RecoveryManager(store).resume(session_id)
            self.assertEqual(recovered["status"], "unknown")
            self.assertTrue(recovered["requires_reconciliation"])
            self.assertFalse(recovered["replayed"])
            self.assertEqual(store.read_session(session_id)["operations"][0]["status"], "unknown")
            self.assertEqual(len(self.backend.container_names), 1)
            self.assertEqual(self.target.read_bytes(), b"value = 1\n")


if __name__ == "__main__":
    unittest.main()
