import os
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from app.execution.process import run_bounded_process


class ExecutionProcessTests(unittest.TestCase):
    def run_python(self, source, **options):
        environment = {name: os.environ[name] for name in ("SystemRoot", "PATH", "TEMP", "TMP") if name in os.environ}
        return run_bounded_process([sys.executable, "-u", "-c", source], environment=environment, **options)

    def test_input_and_nonzero_exit_are_returned_without_shell(self):
        result = self.run_python("import sys; data=sys.stdin.buffer.read(); sys.stdout.buffer.write(data.upper()); sys.stderr.write('error'); sys.exit(7)", input_bytes=b"hello")
        self.assertEqual(result.returncode, 7)
        self.assertEqual(result.output, b"HELLOerror")
        self.assertIsNone(result.reason)

    def test_output_limit_stops_process_and_returns_bounded_prefix(self):
        started = time.monotonic()
        result = self.run_python("import sys,time; sys.stdout.buffer.write(b'x'*1048576); sys.stdout.buffer.flush(); time.sleep(10)", max_output_bytes=4097, timeout_seconds=3)
        self.assertEqual(result.reason, "output_limit")
        self.assertEqual(result.output, b"x" * 4097)
        self.assertIsNotNone(result.returncode)
        self.assertLess(time.monotonic() - started, 2.5)

    def test_cancelled_before_spawn_does_not_start_child(self):
        with patch("app.execution.process.subprocess.Popen") as spawn:
            result = self.run_python("raise SystemExit(0)", cancelled=lambda: True)
        self.assertEqual(result.reason, "cancelled")
        spawn.assert_not_called()

    def test_running_cancellation_reaps_child_even_when_stdin_is_blocked(self):
        original = subprocess.Popen
        children = []

        def spawn(command, **options):
            process = original(command, **options)
            children.append(process)
            return process

        started = time.monotonic()
        with patch("app.execution.process.subprocess.Popen", side_effect=spawn):
            result = self.run_python("import time; time.sleep(10)", input_bytes=b"x" * 1024 * 1024, cancelled=lambda: bool(children), timeout_seconds=3)
        self.assertEqual(result.reason, "cancelled")
        self.assertIsNotNone(children[0].poll())
        self.assertLess(time.monotonic() - started, 2.5)

    def test_timeout_applies_after_stdout_closes(self):
        started = time.monotonic()
        result = self.run_python("import os,time; os.close(1); os.close(2); time.sleep(10)", timeout_seconds=0.1)
        self.assertEqual(result.reason, "timeout")
        self.assertIsNotNone(result.returncode)
        self.assertLess(time.monotonic() - started, 2.5)

    def test_deadline_prevents_spawn_and_limits_running_process(self):
        with patch("app.execution.process.subprocess.Popen") as spawn:
            result = self.run_python("raise SystemExit(0)", deadline=time.monotonic() - 1)
        self.assertEqual(result.reason, "timeout")
        spawn.assert_not_called()
        result = self.run_python("import time; time.sleep(10)", deadline=time.monotonic() + 0.1, timeout_seconds=3)
        self.assertEqual(result.reason, "timeout")

    def test_invalid_resource_limits_are_rejected_without_spawning(self):
        cases = (
            {"timeout_seconds": float("nan")},
            {"timeout_seconds": float("inf")},
            {"timeout_seconds": True},
            {"deadline": float("nan")},
            {"max_output_bytes": 0},
            {"max_output_bytes": 1024 * 1024 + 1},
            {"input_bytes": "not-bytes"},
            {"input_bytes": b"x" * (20 * 1024 * 1024 + 1)},
        )
        with patch("app.execution.process.subprocess.Popen") as spawn:
            for options in cases:
                with self.subTest(options=list(options)), self.assertRaises(ValueError):
                    self.run_python("raise SystemExit(0)", **options)
        spawn.assert_not_called()

    def test_spawn_failure_is_structured(self):
        with patch("app.execution.process.subprocess.Popen", side_effect=OSError("unavailable")):
            result = self.run_python("raise SystemExit(0)")
        self.assertEqual(result.reason, "spawn_failed")
        self.assertIsNone(result.returncode)
        self.assertEqual(result.output, b"")


if __name__ == "__main__":
    unittest.main()
