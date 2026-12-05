from pathlib import Path
import hashlib
import os
import select
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from app.core.workspace_lock import WorkspaceBusyError, WorkspaceWriteLease


BOOTSTRAP = """
import sys
from pathlib import Path
import app.core.workspace_lock as ownership
ownership.ownership_root = lambda: Path(sys.argv[1])
kind, arguments = sys.argv[2], sys.argv[3:]
if True:
    from app.cli.codeatlas import main
    if kind in {'hold_cli', 'hold_crash'}:
        import app.cli.codeatlas as cli
        from app.execution.gate import ExecutionGate
        from app.execution.backend import UnavailableBackend
        from app.policy.authorization import AuthorizationContext
        def hold(args, workspace, config, backend, *, store):
            gate = ExecutionGate(AuthorizationContext('fixture', 'run', str(workspace)), backend, store=store)
            operation = gate.propose_tests({'paths': ['.'], 'start_directory': '.'})['operation_id']
            gate.preview(operation, emit=lambda value: None)
            gate.confirm(operation)
            if kind == 'hold_crash':
                gate.recovery_registry.record_intent('crash-unknown', state_dir=None, session_id='crashed', backend_identity={'action': 'run_tests'})
            print('READY ' + gate.approvals.session_id, flush=True)
            sys.stdin.readline()
            gate.close()
            return 0
        cli.run_command = hold
raise SystemExit(main(arguments))
"""


class WorkspaceLockProcessTests(unittest.TestCase):
    def test_crash_releases_lock_but_expires_approval_and_preserves_unknown(self):
        from app.core.workspace_recovery import WorkspaceRecoveryRegistry, WorkspaceRecoveryError
        from app.agent.persistence import SQLiteStore
        from app.agent.recovery import RecoveryManager
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / 'workspace'
            workspace.mkdir()
            (workspace / 'sample.py').write_text('value = 1\n')
            config = root / 'config.toml'
            config.write_text('[codeatlas]\n')
            state, locks = root / 'state', root / 'locks'
            environment = {key: value for key, value in os.environ.items() if not key.startswith(('CODEATLAS_', 'CODING_AGENT_'))}
            environment['PYTHONUTF8'] = '1'
            process = subprocess.Popen([sys.executable, '-u', '-c', BOOTSTRAP, str(locks), 'hold_crash', '--workspace', str(workspace), '--config', str(config), '--state-dir', str(state), '--run-tests', 'sample.py'], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=environment)
            try:
                line = process.stdout.readline()
                self.assertTrue(line.startswith('READY '), line)
                session = line.split()[1]
                process.kill()
                process.communicate(timeout=10)
                with patch('app.core.workspace_lock.ownership_root', return_value=locks), WorkspaceWriteLease(workspace), SQLiteStore(state, workspace=workspace) as store:
                    result = RecoveryManager(store).resume(session)
                    self.assertTrue(result['requires_reconciliation'])
                    self.assertTrue(all(item['replayed'] is False for item in result['operations']))
                    self.assertEqual(store.read_session(session)['operations'][0]['status'], 'cancelled')
                    with self.assertRaises(WorkspaceRecoveryError):
                        WorkspaceRecoveryRegistry(workspace).ensure_clear()
                    self.assertEqual((workspace / 'sample.py').read_text(), 'value = 1\n')
            finally:
                if process.poll() is None:
                    process.kill()
                    process.communicate(timeout=10)

    def test_fork_child_cannot_extend_dead_parent_ownership(self):
        if os.name == "nt":
            return
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            workspace.mkdir()
            source = """
import os, sys
from pathlib import Path
import app.core.workspace_lock as ownership
ownership.ownership_root = lambda: Path(sys.argv[2])
lease = ownership.WorkspaceWriteLease(sys.argv[1]).acquire()
if os.fork():
    os._exit(0)
print('READY', flush=True)
sys.stdin.readline()
"""
            process = subprocess.Popen([sys.executable, "-u", "-c", source, str(workspace), str(root / "locks")], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                self.assertTrue(select.select([process.stdout], [], [], 10)[0])
                self.assertEqual(process.stdout.readline().strip(), "READY")
                process.wait(timeout=10)
                with patch("app.core.workspace_lock.ownership_root", return_value=root / "locks"):
                    with WorkspaceWriteLease(workspace):
                        pass
            finally:
                process.communicate("stop\n", timeout=10)

    def test_cli_competition_matrix_does_not_change_first_owner(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            workspace.mkdir()
            target = workspace / "sample.py"
            target.write_text("value = 1\n", encoding="utf-8")
            config = root / "config.toml"
            config.write_text("[codeatlas]\n", encoding="utf-8")
            locks = root / "locks"
            environment = {key: value for key, value in os.environ.items() if not key.startswith(("CODEATLAS_", "CODING_AGENT_"))}
            environment["PYTHONUTF8"] = "1"
            def command(kind, state, *arguments):
                return [sys.executable, "-u", "-c", BOOTSTRAP, str(locks), kind, "--workspace", str(workspace), "--config", str(config), "--state-dir", str(state), *arguments]
            for owner_kind in ("hold_cli",):
                with self.subTest(owner=owner_kind):
                    state = root / f"{owner_kind}-state"
                    arguments = ("--port", "0") if owner_kind == "web" else ("--run-tests", "sample.py")
                    owner = subprocess.Popen(command(owner_kind, state, *arguments), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", env=environment)
                    try:
                        line = owner.stdout.readline()
                        self.assertTrue(line.startswith(("READY", "CodeAtlas Web:")), line)
                        before = hashlib.sha256((state / "state.sqlite3").read_bytes()).hexdigest()
                        for contender_kind in ("cli",):
                            other_state = root / f"{owner_kind}-{contender_kind}"
                            args = ("--port", "0") if contender_kind == "web" else ("--run-tests", "sample.py", "--non-interactive")
                            result = subprocess.run(command(contender_kind, other_state, *args), capture_output=True, text=True, encoding="utf-8", env=environment, timeout=20)
                            self.assertNotEqual(result.returncode, 0)
                            self.assertIn("workspace_busy", result.stdout + result.stderr)
                            self.assertFalse(other_state.exists(), "Rejected startup must not open a writable store")
                        memory = subprocess.run([sys.executable, '-c', BOOTSTRAP, str(locks), 'cli', '--workspace', str(workspace), '--config', str(config), '--run-tests', 'sample.py', '--non-interactive'], capture_output=True, text=True, encoding='utf-8', env=environment, timeout=20)
                        self.assertIn('workspace_busy', memory.stdout + memory.stderr)
                        self.assertNotEqual(memory.returncode, 0)
                        probe = subprocess.run([sys.executable, '-c', BOOTSTRAP, str(locks), 'cli', '--workspace', str(workspace), '--config', str(config), '--backend-check'], capture_output=True, text=True, encoding='utf-8', env=environment, timeout=20)
                        self.assertIn('workspace_busy', probe.stdout + probe.stderr)
                        self.assertNotEqual(probe.returncode, 0)
                        fresh_state = root / f'{owner_kind}-check-state'
                        observed = subprocess.run(command('cli', fresh_state, '--check'), capture_output=True, text=True, env=environment, timeout=20)
                        self.assertEqual(observed.returncode, 0, observed.stderr)
                        self.assertFalse(fresh_state.exists())
                        check = subprocess.run([sys.executable, "-c", BOOTSTRAP, str(locks), "cli", "--workspace", str(workspace), "--config", str(config), "--check"], capture_output=True, text=True, env=environment, timeout=20)
                        self.assertEqual(check.returncode, 0, check.stderr)
                        check = subprocess.run(command("cli", state, "--sessions"), capture_output=True, text=True, env=environment, timeout=20)
                        self.assertEqual(check.returncode, 0, check.stderr)
                        self.assertEqual(hashlib.sha256((state / "state.sqlite3").read_bytes()).hexdigest(), before)
                        self.assertEqual(target.read_text(), "value = 1\n")
                    finally:
                        owner.kill()
                        owner.communicate(timeout=10)

    def test_process_conflict_and_crash_release(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            workspace.mkdir()
            locks = root / "locks"
            source = "\n".join([
                "import sys, time",
                "from pathlib import Path",
                "from unittest.mock import patch",
                "from app.core.workspace_lock import WorkspaceWriteLease",
                "with patch('app.core.workspace_lock.ownership_root', return_value=Path(sys.argv[2])):",
                "    lease = WorkspaceWriteLease(sys.argv[1]).acquire()",
                "    print('locked', flush=True)",
                "    time.sleep(60)",
            ])
            child = subprocess.Popen([sys.executable, "-u", "-c", source, str(workspace), str(locks)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                self.assertEqual(child.stdout.readline().strip(), "locked")
                with patch("app.core.workspace_lock.ownership_root", return_value=locks):
                    with self.assertRaises(WorkspaceBusyError):
                        WorkspaceWriteLease(workspace).acquire()
                    child.kill()
                    child.wait(timeout=10)
                    with WorkspaceWriteLease(workspace):
                        pass
            finally:
                if child.poll() is None:
                    child.kill()
                child.communicate(timeout=10)
