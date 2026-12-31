"""Approved local commands; Unix shell selection adapted from Pi shell.ts.

Source revision and license: app/tui/assets/THIRD_PARTY_NOTICES.txt.
"""

import base64
import hashlib
import os
from pathlib import Path
import re
import shutil
import threading
import time

from app.execution.backend import ExecutionBackend
from app.execution.process import run_bounded_process
from app.models.redaction import redact_text
from app.policy.paths import resolve_workspace_path


class LocalBackend(ExecutionBackend):
    def __init__(self, executable=None):
        if executable is not None and not Path(executable).is_absolute():
            raise ValueError("The shell launcher must be a trusted absolute path.")
        if executable is None:
            installed = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "PowerShell/7/pwsh.exe"
            if os.name == "nt":
                executable = str(installed) if installed.is_file() else shutil.which("pwsh")
            else:
                executable = "/bin/bash" if os.access("/bin/bash", os.X_OK) else shutil.which("bash") or "/bin/sh"
        self.shell = "PowerShell" if os.name == "nt" else "bash" if executable and Path(executable).name == "bash" else "sh"
        self.executable = str(Path(executable).resolve(strict=True)) if executable and Path(executable).is_file() else None
        if os.name == "nt" and self.executable and Path(self.executable).suffix.casefold() != ".exe":
            raise ValueError("The Windows shell launcher must be a trusted EXE.")
        if os.name != "nt" and self.executable and Path(executable).name not in {"bash", "sh", "dash"}:
            raise ValueError("Unix shells support only Bash or POSIX sh.")
        self.version = None
        self._fingerprint = None
        self._lock = threading.RLock()

    def validate_workspace(self, workspace):
        if self.executable and Path(self.executable).is_relative_to(Path(workspace).resolve(strict=True)):
            raise ValueError("The shell launcher must be outside the workspace.")

    def _stamp(self):
        return hashlib.sha256(Path(self.executable).read_bytes()).hexdigest() if self.executable else None

    @staticmethod
    def _environment():
        return {key: value for key, value in os.environ.items() if not key.upper().startswith(("CODEATLAS_MODEL_", "CODING_MODEL_", "BASH_FUNC_")) and key.upper() not in {"OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "BASH_ENV", "ENV", "SHELLOPTS", "BASHOPTS"}}

    def _command(self, script):
        if os.name != "nt":
            return [self.executable, *(["--noprofile", "--norc"] if self.shell == "bash" else []), "-c", script]
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        return [self.executable, "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded]

    def identity(self):
        with self._lock:
            return {"name": "local", "isolation": False, "shell": self.shell, "executable": self.executable, "version": self.version, "executable_sha256": self._fingerprint, "approval": "each_command"}

    def capabilities(self):
        return {"execution": self.executable is not None, "isolation": False, "network": "inherited",
                "host_mounts": True, "resource_limits": {"timeout_seconds": 120, "output_bytes": 12000},
                "credentials_injected": False, "fallback_allowed": False,
                "notice": "Local execution uses current user permissions and can access files outside the workspace; it is not a sandbox."}

    def check(self):
        with self._lock:
            self.version = self._fingerprint = None
            if self.executable is None:
                return self._unavailable("powershell7_not_installed" if os.name == "nt" else "shell_unavailable")
            try:
                stamp = self._stamp()
                script = "$PSVersionTable.PSVersion.ToString()" if os.name == "nt" else 'printf "%s" "$BASH_VERSION"' if self.shell == "bash" else "printf 'POSIX-sh'"
                result = run_bounded_process(self._command(script), environment=self._environment(), managed_tree=True, max_output_bytes=1024)
                version = result.output.decode("utf-8", errors="replace").strip()
                valid = re.fullmatch(r"7\.\d+\.\d+(?:[-+][A-Za-z0-9.-]+)?", version) if os.name == "nt" else re.fullmatch(r"\d+\.\d+\.\d+(?:\(\d+\))?(?:[-A-Za-z0-9.+]*)", version) if self.shell == "bash" else version == "POSIX-sh"
                if not result.cleanup_confirmed:
                    return {"status": "unknown", "execution_enabled": False, "cleanup_confirmed": False, "backend": self.identity(), "error": {"code": "cleanup_unconfirmed"}}
                if result.reason or result.returncode != 0 or not valid or self._stamp() != stamp:
                    return self._unavailable("shell_probe_failed")
                self.version, self._fingerprint = version, stamp
            except OSError:
                return self._unavailable("shell_unavailable")
            return {"status": "ready", "execution_enabled": True, "cleanup_confirmed": True, "backend": self.identity()}

    def _unavailable(self, code):
        message = "Local execution unavailable; Windows requires PowerShell 7 and will not fall back to 5.1." if os.name == "nt" else "Local execution unavailable; check the installation and execute permissions of Bash or /bin/sh."
        return {"status": "unavailable", "execution_enabled": False, "cleanup_confirmed": True, "backend": self.identity(), "error": {"code": code, "message": message}}

    def run_tests(self, snapshot, arguments, *, cancelled=None, deadline=None):
        return self._unavailable("container_tests_only")

    def run_command(self, workspace, arguments, *, cancelled=None, deadline=None):
        with self._lock:
            try:
                if not self.version or self._stamp() != self._fingerprint:
                    return self._unavailable("shell_changed")
                cwd = resolve_workspace_path(Path(workspace), arguments["cwd"], expect="directory")
                script = arguments["command"]
                if os.name == "nt":
                    script = "$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue'; [Console]::OutputEncoding=[Text.UTF8Encoding]::new($false); $OutputEncoding=[Console]::OutputEncoding; $global:LASTEXITCODE=0; try {\n" + script + "\nif (-not $?) { exit 1 }; exit $LASTEXITCODE\n} catch { [Console]::Error.WriteLine($_.ToString()); exit 1 }"
                started = time.monotonic()
                result = run_bounded_process(self._command(script), environment=self._environment(), cwd=cwd, timeout_seconds=arguments["timeout_seconds"], max_output_bytes=12000, cancelled=cancelled, deadline=deadline, managed_tree=True)
            except OSError:
                return self._unavailable("shell_unavailable")
            status = "unknown" if not result.cleanup_confirmed else "cancelled" if result.reason == "cancelled" else "succeeded" if result.reason is None and result.returncode == 0 else "failed"
            payload = {"status": status, "exit_code": result.returncode, "output": redact_text(result.output.decode("utf-8", errors="replace")), "elapsed_ms": round((time.monotonic() - started) * 1000), "cleanup_confirmed": result.cleanup_confirmed, "runtime": self.identity()}
            if result.reason:
                payload["error"] = {"code": result.reason}
            return payload
