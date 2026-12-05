import hashlib
import importlib.util
import io
import json
import os
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import shutil

from app.cli.codeatlas import main
from app.execution.backend import ExecutionBackend


class TerminalBuffer(io.StringIO):
    def __init__(self, *, tty):
        super().__init__()
        self.tty = tty

    def isatty(self):
        return self.tty


class FixtureBackend(ExecutionBackend):
    def __init__(self, result):
        self.result = dict(result)
        self.calls = 0

    def identity(self):
        return {"name": "test-double", "network": "none"}

    def check(self):
        return {"status": "ready", "cleanup_confirmed": True}

    def run_tests(self, snapshot, arguments, *, cancelled=None, deadline=None):
        self.calls += 1
        return dict(self.result)


class Phase5cCliTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.target = self.workspace / "module.py"
        self.target.write_text("value = 1\n", encoding="utf-8")
        self.plan = self.root / "patch.json"
        self.plan.write_text(
            json.dumps(
                {
                    "changes": [
                        {
                            "path": "module.py",
                            "base_sha256": hashlib.sha256(self.target.read_bytes()).hexdigest(),
                            "content": "value = 2\n",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )

    def invoke(self, *arguments, tty=False, answer="no"):
        stdout = TerminalBuffer(tty=tty)
        stderr = TerminalBuffer(tty=tty)
        with (
            redirect_stdout(stdout),
            redirect_stderr(stderr),
            patch("builtins.input", return_value=answer),
            patch("app.cli.codeatlas.sys.stdin.isatty", return_value=tty),
            patch("app.cli.codeatlas.sys.stdout.isatty", return_value=tty),
        ):
            code = main(["--workspace", str(self.workspace), *arguments])
        lines = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
        return code, lines, stderr.getvalue()

    def test_tty_check_renders_absolute_paths_to_stderr(self):
        config_file = self.root / "config.toml"
        config_file.write_text("[codeatlas]\n", encoding="utf-8")
        state_dir = self.root / "state"
        code, lines, stderr = self.invoke("--check", "--config", str(config_file), "--state-dir", str(state_dir), tty=True)

        self.assertEqual(code, 0)
        self.assertEqual(lines[-1]["cli_exit_code"], code)
        self.assertIn(str(self.workspace), stderr)
        self.assertIn(str(config_file), stderr)
        self.assertIn(str(state_dir), stderr)
        self.assertIn("state", stderr.lower())
        self.assertIn("workspace", stderr.lower())

    def test_non_tty_check_keeps_stderr_quiet_and_stdout_jsonl(self):
        code, lines, stderr = self.invoke("--check", tty=False)

        self.assertEqual(code, 0)
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[-1]["contract"], "codeatlas-cli/v1")
        self.assertEqual(stderr, "")

    def test_redirected_stderr_suppresses_renderer_with_tty_stdout(self):
        stdout = TerminalBuffer(tty=True)
        stderr = TerminalBuffer(tty=False)
        with (
            redirect_stdout(stdout),
            redirect_stderr(stderr),
            patch("app.cli.codeatlas.sys.stdin.isatty", return_value=True),
            patch("app.cli.codeatlas.sys.stdout.isatty", return_value=True),
        ):
            code = main(["--workspace", str(self.workspace), "--check"])

        payload = json.loads(stdout.getvalue().splitlines()[-1])
        self.assertEqual(code, 0)
        self.assertEqual(payload["cli_exit_code"], code)
        self.assertEqual(stderr.getvalue(), "")

    def test_tty_and_non_tty_stdout_contracts_match(self):
        tty_code, tty_lines, tty_stderr = self.invoke("--check", tty=True)
        pipe_code, pipe_lines, pipe_stderr = self.invoke("--check", tty=False)

        self.assertEqual((tty_code, pipe_code), (0, 0))
        self.assertEqual(tty_stderr != "", True)
        self.assertEqual(pipe_stderr, "")
        volatile = {"event_id", "invocation_id", "timestamp"}
        tty_payload = {key: value for key, value in tty_lines[-1].items() if key not in volatile}
        pipe_payload = {key: value for key, value in pipe_lines[-1].items() if key not in volatile}
        self.assertEqual(tty_payload, pipe_payload)

    def test_tty_patch_preview_renders_diff_and_approval_hint(self):
        code, lines, stderr = self.invoke("--patch", str(self.plan), tty=True)

        self.assertEqual(code, 1)
        self.assertEqual(lines[-1]["outcome"], "denied")
        self.assertIn("module.py", stderr)
        self.assertIn("value = 2", stderr)
        self.assertIn("approve", stderr)
        self.assertIn(str(self.workspace), stderr)
        self.assertEqual(self.target.read_text(encoding="utf-8"), "value = 1\n")

    def test_non_tty_patch_is_machine_only_without_stderr_rendering(self):
        code, lines, stderr = self.invoke("--patch", str(self.plan), tty=False)

        self.assertEqual(code, 3)
        self.assertEqual([line["event_type"] for line in lines], ["approval_preview", "result"])
        self.assertEqual(stderr, "")
        self.assertEqual(self.target.read_text(encoding="utf-8"), "value = 1\n")

    def test_non_interactive_flag_suppresses_tty_renderer_and_prompt(self):
        stdout = TerminalBuffer(tty=True)
        stderr = TerminalBuffer(tty=True)
        with (
            redirect_stdout(stdout),
            redirect_stderr(stderr),
            patch("app.cli.codeatlas.sys.stdin.isatty", return_value=True),
            patch("app.cli.codeatlas.sys.stdout.isatty", return_value=True),
            patch("builtins.input", side_effect=AssertionError("non-interactive mode prompted")),
        ):
            code = main(["--workspace", str(self.workspace), "--non-interactive", "--patch", str(self.plan)])

        lines = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
        self.assertEqual(code, 3)
        self.assertEqual(lines[-1]["outcome"], "awaiting_approval")
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(self.target.read_text(encoding="utf-8"), "value = 1\n")

    def test_non_interactive_parse_error_keeps_stderr_quiet(self):
        stdout = TerminalBuffer(tty=True)
        stderr = TerminalBuffer(tty=True)
        with (
            redirect_stdout(stdout),
            redirect_stderr(stderr),
            patch("app.cli.codeatlas.sys.stdin.isatty", return_value=True),
            patch("app.cli.codeatlas.sys.stdout.isatty", return_value=True),
            patch("builtins.input", side_effect=AssertionError("parse errors must not prompt")),
        ):
            code = main(["--workspace", str(self.workspace), "--non-interactive", "--unknown"])

        lines = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
        self.assertEqual(code, 2)
        self.assertEqual(lines[-1]["outcome"], "invalid_arguments")
        self.assertEqual(lines[-1]["cli_exit_code"], 2)
        self.assertEqual(stderr.getvalue(), "")

    def test_mixed_tty_streams_keep_approvals_noninteractive(self):
        tests_directory = self.workspace / "tests"
        tests_directory.mkdir()
        (tests_directory / "test_smoke.py").write_text("def test_smoke():\n    assert True\n", encoding="utf-8")
        backend = FixtureBackend({"status": "succeeded", "exit_code": 0, "cleanup_confirmed": True, "tests_run": 1})
        commands = (("--patch", str(self.plan)), ("--run-tests", "tests"))

        for command in commands:
            with self.subTest(command=command):
                stdout = TerminalBuffer(tty=True)
                stderr = TerminalBuffer(tty=False)
                with (
                    redirect_stdout(stdout),
                    redirect_stderr(stderr),
                    patch("app.cli.codeatlas.configured_backend", return_value=backend),
                    patch("app.cli.codeatlas.sys.stdin.isatty", return_value=True),
                    patch("app.cli.codeatlas.sys.stdout.isatty", return_value=True),
                    patch("app.cli.codeatlas.sys.stderr.isatty", return_value=False),
                    patch("builtins.input", side_effect=AssertionError("mixed TTY must not read input")),
                ):
                    code = main(["--workspace", str(self.workspace), *command])
                lines = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
                self.assertEqual(code, 3)
                self.assertEqual(lines[-1]["outcome"], "awaiting_approval")
                self.assertEqual(lines[-1]["cli_exit_code"], 3)
                self.assertTrue(lines[-1]["terminal"])
                self.assertEqual(stderr.getvalue(), "")
                self.assertEqual(backend.calls, 0)

    def test_tty_invalid_configuration_renders_error_context(self):
        missing = self.root / "missing-workspace"
        stdout = TerminalBuffer(tty=True)
        stderr = TerminalBuffer(tty=True)
        with (
            redirect_stdout(stdout),
            redirect_stderr(stderr),
            patch("app.cli.codeatlas.sys.stdin.isatty", return_value=True),
            patch("app.cli.codeatlas.sys.stdout.isatty", return_value=True),
        ):
            code = main(["--check", "--workspace", str(missing)])

        lines = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
        self.assertEqual(code, 2)
        self.assertEqual(lines[-1]["outcome"], "invalid_configuration")
        rendered_error = stderr.getvalue()
        self.assertIn("invalid", rendered_error.lower())
        self.assertIn(str(missing), rendered_error)

    def test_console_script_module_runs_from_different_cwd_with_absolute_workspace(self):
        outside = self.root / "outside"
        outside.mkdir()
        environment = os.environ.copy()
        environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
        process = subprocess.run(
            [sys.executable, "-m", "app.cli.codeatlas", "--workspace", str(self.workspace), "--check"],
            cwd=outside,
            env=environment,
            capture_output=True,
            text=True,
        )

        self.assertEqual(process.returncode, 0)
        payload = json.loads(process.stdout.splitlines()[-1])
        self.assertEqual(Path(payload["workspace"]), self.workspace.resolve())
        self.assertEqual(payload["cli_exit_code"], process.returncode)
        self.assertEqual(process.stderr, "")

    @unittest.skipUnless(
        all(importlib.util.find_spec(name) for name in ("pip", "setuptools", "venv")),
        "需要本地 pip、setuptools 和 venv",
    )
    def test_built_wheel_console_script_runs_from_two_working_directories(self):
        project_root = Path(__file__).resolve().parents[1]
        clean_env = os.environ.copy()
        clean_env.pop("PYTHONPATH", None)
        clean_env.pop("PYTHONHOME", None)
        for key in tuple(clean_env):
            if key.startswith(("CODEATLAS_", "CODING_")):
                clean_env.pop(key, None)
        build_source = self.root / "build-source"
        build_source.mkdir()
        shutil.copy2(project_root / "pyproject.toml", build_source)
        shutil.copy2(project_root / "README.md", build_source)
        shutil.copytree(project_root / "app", build_source / "app", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        wheel_dir = self.root / "wheelhouse"
        wheel_dir.mkdir()
        build = subprocess.run(
            [
                sys.executable,
                "-m",
                "pip",
                "wheel",
                "--no-deps",
                "--no-index",
                "--no-build-isolation",
                "--wheel-dir",
                str(wheel_dir),
                str(build_source),
            ],
            cwd=build_source,
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(build.returncode, 0, build.stderr[-1000:])
        wheels = sorted(wheel_dir.glob("*.whl"))
        self.assertEqual(len(wheels), 1)
        venv_dir = self.root / "venv"
        create_venv = subprocess.run(
            [sys.executable, "-m", "venv", str(venv_dir)],
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(create_venv.returncode, 0, create_venv.stderr[-1000:])
        executable_dir = venv_dir / ("Scripts" if os.name == "nt" else "bin")
        venv_python = executable_dir / ("python.exe" if os.name == "nt" else "python")
        script = executable_dir / ("codeatlas.exe" if os.name == "nt" else "codeatlas")
        install_command = [str(venv_python), "-m", "pip", "--isolated", "install"]
        if wheelhouse := os.environ.get("CODEATLAS_TEST_WHEELHOUSE"):
            install_command += ["--no-index", "--find-links", wheelhouse]
        install = subprocess.run(
            [*install_command, str(wheels[-1])],
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(install.returncode, 0, install.stderr[-1000:])
        dependencies = subprocess.run(
            [str(venv_python), "-m", "pip", "check"], env=clean_env,
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(dependencies.returncode, 0, dependencies.stdout + dependencies.stderr)
        self.assertTrue(script.is_file())
        clean_env["APPDATA"] = str(self.root / "config-home")
        clean_env["LOCALAPPDATA"] = str(self.root / "state-home")
        clean_env["XDG_CONFIG_HOME"] = str(self.root / "config-home")
        clean_env["XDG_STATE_HOME"] = str(self.root / "state-home")
        default_state = None
        for name in ("first", "second"):
            cwd = self.root / name
            cwd.mkdir()
            process = subprocess.run(
                [str(script), "--workspace", str(self.workspace), "--persist", "--check"],
                cwd=cwd,
                env=clean_env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(process.returncode, 0, process.stderr)
            payload = json.loads(process.stdout.splitlines()[-1])
            self.assertEqual(Path(payload["workspace"]), self.workspace.resolve())
            self.assertTrue(payload["persistence_enabled"])
            state_database = Path(payload["state_database"])
            self.assertTrue(state_database.is_absolute())
            self.assertFalse(state_database.is_relative_to(self.workspace))
            self.assertEqual(state_database.parent, Path(payload["default_state_directory"]))
            if default_state is None:
                default_state = payload["default_state_directory"]
            self.assertEqual(payload["default_state_directory"], default_state)
            self.assertEqual(payload["cli_exit_code"], process.returncode)
            self.assertEqual(process.stderr, "")


if __name__ == "__main__":
    unittest.main()
