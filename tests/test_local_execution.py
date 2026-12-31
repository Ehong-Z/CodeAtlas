import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from app.agent.chat import create_chat_gate
from app.cli.codeatlas import configured_backend
from app.core.config import ConfigurationError, load_cli_settings
from app.execution.local import LocalBackend
from app.execution.process import ProcessResult, run_bounded_process
from app.execution.process_tree import ProcessTree
from app.policy.approvals import ApprovalConflict
from app.tools.controlled import ControlledToolRegistry
from app.agent.chat import ChatRunner
from app.agent.persistence import SQLiteStore
from app.agent.recovery import RecoveryManager
from tests.fake_model import FakeModel
from tests.test_coding_workflow import response


class LocalExecutionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def backend(self):
        backend = LocalBackend()
        self.assertEqual(backend.check()["status"], "ready")
        return backend

    def test_real_shell_probe_and_execution_use_same_absolute_executable(self):
        backend = self.backend()
        self.assertFalse(backend.capabilities()["isolation"])
        self.assertTrue(backend.capabilities()["host_mounts"])
        identity = backend.identity()
        self.assertTrue(Path(identity["executable"]).is_absolute())
        command = "$PSVersionTable.PSVersion.ToString()" if os.name == "nt" else 'printf "%s" "$BASH_VERSION"' if identity["shell"] == "bash" else "printf POSIX-sh"
        result = backend.run_command(self.root, {"command": command, "cwd": ".", "timeout_seconds": 10})
        self.assertEqual(result["status"], "succeeded", result)
        self.assertEqual(result["output"].strip(), identity["version"])
        self.assertEqual(result["runtime"], identity)
        self.assertTrue(result["cleanup_confirmed"])

    def test_approval_is_required_single_use_and_denial_does_not_execute(self):
        backend = self.backend()
        gate = create_chat_gate(self.root, backend, actor="user", run_id="local")
        self.addCleanup(gate.close)
        command = "Set-Content marker approved" if os.name == "nt" else "printf approved > marker"
        arguments = {"command": command}
        operation = gate.propose_command(arguments)["operation_id"]
        self.assertFalse((self.root / "marker").exists())
        with self.assertRaises(ApprovalConflict):
            gate.execute(operation)
        with self.assertRaises(ApprovalConflict):
            gate.confirm(operation)
        previews = []
        gate.preview(operation, emit=previews.append)
        self.assertIn("command", previews[0])
        gate.confirm(operation)
        result = gate.execute(operation)
        self.assertEqual(result["status"], "succeeded", result)
        self.assertEqual((self.root / "marker").read_text().strip(), "approved")
        with self.assertRaises(ApprovalConflict):
            gate.execute(operation)
        denied = {"command": "echo denied"}
        operation = gate.propose_command(denied)["operation_id"]
        gate.deny(operation)
        self.assertEqual(gate.propose_command(denied)["error"]["code"], "previously_denied")

    def test_local_registry_describes_checked_shell_and_hides_container_tests(self):
        backend = self.backend()
        gate = create_chat_gate(self.root, backend, actor="user", run_id="registry")
        self.addCleanup(gate.close)
        registry = ControlledToolRegistry(gate)
        schemas = registry.schemas()
        commands = [s for s in schemas if s["name"] == "run_command"]
        self.assertEqual(len(commands), 1)
        self.assertIn(backend.version, commands[0]["description"])
        self.assertIn(backend.executable, commands[0]["description"])
        self.assertNotIn("run_tests", [s["name"] for s in schemas])
        backend.version = "new-observed-version"
        self.assertIn(backend.version, next(s for s in registry.schemas() if s["name"] == "run_command")["description"])

    def test_changed_shell_identity_invalidates_approval(self):
        backend = self.backend()
        gate = create_chat_gate(self.root, backend, actor="user", run_id="change")
        self.addCleanup(gate.close)
        operation = gate.propose_command({"command": "echo hello"})["operation_id"]
        gate.preview(operation, emit=lambda p: None)
        backend.version = "changed"
        with self.assertRaises(ApprovalConflict):
            gate.confirm(operation)

    def test_replaced_executable_is_never_executed(self):
        backend = self.backend()
        with patch.object(backend, "_stamp", return_value="changed"), patch("app.execution.local.run_bounded_process") as launch:
            result = backend.run_command(self.root, {"command": "echo hello", "cwd": ".", "timeout_seconds": 1})
        self.assertEqual(result["error"]["code"], "shell_changed")
        launch.assert_not_called()

    def test_wrong_version_or_probe_failure_never_enables_execution(self):
        backend = LocalBackend()
        versions = (b"invalid-version", b"5.1.1") if os.name == "nt" else (b"invalid-version",)
        for version in versions:
            with self.subTest(version=version), patch("app.execution.local.run_bounded_process", return_value=ProcessResult(0, version)):
                self.assertEqual(backend.check()["status"], "unavailable")
            self.assertIsNone(backend.version)

    def test_config_modes_precedence_and_missing_shell(self):
        settings = load_cli_settings({"execution_mode": "local", "workspace": str(self.root)}, {"CODEATLAS_EXECUTION_MODE": "disabled"}, cwd=self.root)
        self.assertIsInstance(configured_backend(settings), LocalBackend)
        with self.assertRaises(ConfigurationError):
            load_cli_settings({"execution_mode": "automatic"}, {}, cwd=self.root)
        backend = LocalBackend(str(self.root / "missing.exe"))
        self.assertEqual(backend.check()["status"], "unavailable")

    def test_command_validation(self):
        gate = create_chat_gate(self.root, LocalBackend(), actor="user", run_id="validation")
        self.addCleanup(gate.close)
        for arguments in ({"command": ""}, {"command": "ok", "cwd": ".."}, {"command": "ok", "timeout_seconds": True}, {"command": "ok", "timeout_seconds": 121}, {"command": "ok", "extra": 1}):
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                gate.propose_command(arguments)

    def test_chat_without_handler_pauses_before_execution(self):
        backend = self.backend()
        gate = create_chat_gate(self.root, backend, actor="user", run_id="chat-pause")
        self.addCleanup(gate.close)
        registry = ControlledToolRegistry(gate)
        model = FakeModel([response("run_command", {"command": "echo hello"})])
        runner = ChatRunner(model=model, workspace=self.root, tool_registry=registry)
        with patch.object(backend, "run_command", wraps=backend.run_command) as execute:
            result = runner.ask("运行命令")
        self.assertEqual(result.status, "awaiting_approval")
        execute.assert_not_called()

    def test_persistence_and_recovery_never_replay_commands(self):
        workspace = self.root / "workspace"
        workspace.mkdir()
        backend = self.backend()
        with SQLiteStore(self.root / "state", workspace=workspace) as store:
            gate = create_chat_gate(workspace, backend, actor="user", run_id="persistent", store=store)
            self.addCleanup(gate.close)
            operation = gate.propose_command({"command": "echo hello"})["operation_id"]
            gate.preview(operation, emit=lambda p: None)
            gate.confirm(operation)
            result = gate.execute(operation)
            self.assertEqual(result["status"], "succeeded", result)
            records = store.read_session(gate.approvals.session_id)
            self.assertEqual(records["operations"][0]["action"], "run_command")
            self.assertEqual(records["operations"][0]["status"], "succeeded")
            self.assertNotEqual(records["checkpoints"][-1]["snapshot_status"], "captured")
            pending = gate.propose_command({"command": "echo never-replay"})["operation_id"]
            gate.preview(pending, emit=lambda p: None)
            gate.confirm(pending)
            with patch.object(backend, "run_command") as execute:
                RecoveryManager(store).resume(gate.approvals.session_id)
            execute.assert_not_called()
            recovered = store.read_session(gate.approvals.session_id)
            self.assertEqual(next(op for op in recovered["operations"] if op["operation_id"] == pending)["status"], "cancelled")

    def test_actual_nonzero_and_powershell_errors_are_failures(self):
        backend = self.backend()
        commands = ["exit 9"]
        if os.name == "nt":
            commands.extend(["Get-Item 'Z:\\codeatlas-not-existing'", "& '" + sys.executable + "' -c 'import sys;sys.exit(4)'"])
        for command in commands:
            with self.subTest(command=command):
                result = backend.run_command(self.root, {"command": command, "cwd": ".", "timeout_seconds": 10})
                self.assertEqual(result["status"], "failed", result)
                self.assertNotEqual(result["exit_code"], 0)

    def test_local_environment_keeps_dev_tools_and_strips_model_credentials(self):
        with patch.dict(os.environ, {"CODEATLAS_MODEL_API_KEY": "secret", "CODING_MODEL_API_KEY": "legacy", "OPENAI_API_KEY": "other", "DEV_TOOL_HOME": "keep", "BASH_ENV": "/tmp/injected", "ENV": "/tmp/injected", "SHELLOPTS": "xtrace", "BASHOPTS": "extdebug", "BASH_FUNC_printf%%": "() { echo injected; }"}):
            environment = LocalBackend._environment()
        self.assertNotIn("CODEATLAS_MODEL_API_KEY", environment)
        self.assertNotIn("CODING_MODEL_API_KEY", environment)
        self.assertNotIn("OPENAI_API_KEY", environment)
        for name in ("BASH_ENV", "ENV", "SHELLOPTS", "BASHOPTS", "BASH_FUNC_printf%%"):
            self.assertNotIn(name, environment)
        self.assertEqual(environment["DEV_TOOL_HOME"], "keep")

    def test_real_timeout_cancellation_and_output_limit_clean_process_tree(self):
        marker = self.root / "child-survived"
        child = "import time,pathlib;time.sleep(3);pathlib.Path(" + repr(str(marker)) + ").write_text('bad')"
        script = "import subprocess,sys,time;subprocess.Popen([sys.executable,'-c'," + repr(child) + "]);print('started',flush=True);time.sleep(20)"
        for reason in ("timeout", "cancelled", "output_limit"):
            started = time.monotonic()
            command = script if reason != "output_limit" else script.replace("print('started',flush=True)", "print('x'*10000,flush=True)")
            result = run_bounded_process([sys.executable, "-c", command], environment=dict(os.environ), timeout_seconds=0.5 if reason == "timeout" else 5, cancelled=(lambda: time.monotonic() - started > 0.5) if reason == "cancelled" else None, max_output_bytes=100, managed_tree=True)
            self.assertEqual(result.reason, reason)
            self.assertTrue(result.cleanup_confirmed)
            self.assertLessEqual(len(result.output), 100)
        time.sleep(3.2)
        self.assertFalse(marker.exists())

    def test_normal_parent_exit_also_cleans_detached_child(self):
        script = "import subprocess,sys;subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)"
        result = run_bounded_process([sys.executable, "-c", script], environment=dict(os.environ), managed_tree=True)
        self.assertEqual(result.returncode, 0)
        self.assertTrue(result.cleanup_confirmed)


class UnixShellTests(unittest.TestCase):
    def test_macos_stops_group_before_kill_and_stop_failure_never_prevents_kill(self):
        for stop_error in (None, OSError("cannot stop")):
            with self.subTest(stop_error=stop_error is not None), patch("app.execution.process_tree.os", SimpleNamespace(name="posix", killpg=Mock(side_effect=[stop_error, None]))) as platform, patch("app.execution.process_tree.sys.platform", "darwin"), patch("app.execution.process_tree.signal", SimpleNamespace(SIGSTOP=19, SIGKILL=9)):
                tree = ProcessTree()
                tree.process = SimpleNamespace(pid=321)
                self.assertTrue(tree.close())
                self.assertEqual([call.args for call in platform.killpg.call_args_list], [(321, 19), (321, 9)])

    def test_unix_selection_prefers_system_bash_then_path_then_sh(self):
        for system, on_path, expected in ((True, "/tools/bash", "/bin/bash"),
                                          (False, "/tools/bash", "/tools/bash"),
                                          (False, None, "/bin/sh")):
            with self.subTest(system=system, on_path=on_path), patch("app.execution.local.os", wraps=os) as platform, patch("app.execution.local.Path") as path, patch("app.execution.local.shutil.which", return_value=on_path):
                platform.name = "posix"
                platform.access.return_value = system
                path.return_value.is_file.return_value = True
                path.return_value.name = Path(expected).name
                backend = LocalBackend()
                path.assert_any_call(expected)
                self.assertEqual(backend.shell, "bash" if expected.endswith("bash") else "sh")

    def test_bash_probe_command_identity_and_model_syntax_agree(self):
        with tempfile.TemporaryDirectory() as directory:
            executable = Path(directory) / "bash"
            executable.write_bytes(b"synthetic executable")
            with patch("app.execution.local.os", wraps=os) as platform, patch("app.execution.local.run_bounded_process", return_value=ProcessResult(0, b"5.2.15(1)-release")) as launch:
                platform.name = "posix"
                backend = LocalBackend(str(executable))
                checked = backend.check()
                self.assertEqual(checked["status"], "ready")
                self.assertEqual(checked["backend"]["shell"], "bash")
                self.assertEqual(backend.version, "5.2.15(1)-release")
                self.assertEqual(launch.call_args.args[0], [str(executable.resolve()), "--noprofile", "--norc", "-c", 'printf "%s" "$BASH_VERSION"'])
                launch.return_value = ProcessResult(0, b"ok")
                result = backend.run_command(Path(directory), {"command": "printf ok", "cwd": ".", "timeout_seconds": 1})
                self.assertEqual(result["status"], "succeeded")
                self.assertEqual(result["runtime"], checked["backend"])
                self.assertEqual(launch.call_args.args[0], [str(executable.resolve()), "--noprofile", "--norc", "-c", "printf ok"])
                self.assertTrue(launch.call_args.kwargs["managed_tree"])
            registry = object.__new__(ControlledToolRegistry)
            registry.gate = SimpleNamespace(backend=backend)
            self.assertIn("Use Bash syntax", registry._command_description())
            self.assertNotIn("PowerShell", registry._command_description())
            for invalid in (b"POSIX-sh", b"", b"injected\n5.2.1", b"5.2.1\x1b[0m"):
                with self.subTest(invalid=invalid), patch("app.execution.local.os", wraps=os) as platform, patch("app.execution.local.run_bounded_process", return_value=ProcessResult(0, invalid)):
                    platform.name = "posix"
                    self.assertEqual(backend.check()["status"], "unavailable")
                    self.assertIsNone(backend.version)

    def test_sh_fallback_retains_posix_arguments_and_reports_no_fake_version(self):
        with tempfile.TemporaryDirectory() as directory:
            executable = Path(directory) / "sh"
            executable.write_bytes(b"synthetic executable")
            with patch("app.execution.local.os", wraps=os) as platform, patch("app.execution.local.run_bounded_process", return_value=ProcessResult(0, b"POSIX-sh")) as launch:
                platform.name = "posix"
                backend = LocalBackend(str(executable))
                self.assertEqual(backend.check()["status"], "ready")
                self.assertEqual(backend.identity()["shell"], "sh")
                self.assertEqual(launch.call_args.args[0], [str(executable.resolve()), "-c", "printf 'POSIX-sh'"])
                backend.executable = None
                result = backend.check()
                self.assertEqual(result["error"]["code"], "shell_unavailable")
                self.assertNotIn("Windows", result["error"]["message"])

    def test_model_description_uses_posix_syntax_for_sh(self):
        registry = object.__new__(ControlledToolRegistry)
        registry.gate = SimpleNamespace(backend=SimpleNamespace(identity=lambda: {"shell": "sh", "version": "POSIX-sh", "executable": "/bin/sh"}))
        self.assertIn("Use only POSIX sh syntax", registry._command_description())
        self.assertNotIn("$env:", registry._command_description())

    def test_real_unix_bash_ignores_startup_injection_and_runs_bash_syntax(self):
        if os.name == "nt":
            return
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            injection = root / "startup"
            injection.write_text("printf injected; exit 19\n", encoding="utf-8")
            with patch.dict(os.environ, {"BASH_ENV": str(injection), "ENV": str(injection), "SHELLOPTS": "xtrace", "BASH_FUNC_printf%%": "() { echo injected; }"}):
                backend = LocalBackend()
                self.assertEqual(backend.check()["status"], "ready")
                command = 'values=(first second); [[ ${values[1]} == second ]] && printf "中文\\n"' if backend.shell == "bash" else 'printf "中文\\n"'
                result = backend.run_command(root, {"command": command, "cwd": ".", "timeout_seconds": 5})
                self.assertEqual(result["status"], "succeeded", result)
                self.assertEqual(result["output"], "中文\n")
                self.assertTrue(result["cleanup_confirmed"])
