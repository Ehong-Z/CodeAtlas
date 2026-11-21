import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from app.cli.codeatlas import main
from app.runtime.model import FakeModel


def response(content="完成"):
    return {"choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}]}


class TerminalBuffer(io.StringIO):
    def __init__(self, *, tty):
        super().__init__()
        self.tty = tty

    def isatty(self):
        return self.tty


class Phase6aCliTests(unittest.TestCase):
    def test_split_credentials_never_enter_stdout_stderr_or_history(self):
        secret = "sk-private-stream-6a-key"

        class StreamingModel:
            def stream(self, messages, tools=None):
                yield {"type": "delta", "text": "result " + secret[:9]}
                yield {"type": "delta", "text": secret[9:] + "\nAuthoriz"}
                yield {"type": "delta", "text": "ation: Bearer unknown-credential-value\nend"}
                yield {"type": "done", "finish_reason": "stop"}

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            workspace.mkdir()
            stdout, stderr = TerminalBuffer(tty=True), TerminalBuffer(tty=True)
            stdin = TerminalBuffer(tty=True)
            stdin.write("hello\n")
            stdin.seek(0)
            with redirect_stdout(stdout), redirect_stderr(stderr), patch("app.cli.codeatlas.sys.stdin", stdin), patch("app.cli.codeatlas.build_chat_model", return_value=StreamingModel()), patch.dict(os.environ, {"CODEATLAS_MODEL_API_KEY": secret}):
                code = main(["--workspace", str(workspace), "--state-dir", str(root / "state"), "--chat"])
            self.assertEqual(code, 0)
            for output in (stdout.getvalue(), stderr.getvalue()):
                self.assertNotIn(secret, output)
                self.assertNotIn("unknown-credential-value", output)
                self.assertIn("end", output)
            for target in (root / "state").iterdir():
                if target.is_file():
                    self.assertNotIn(secret.encode(), target.read_bytes())
                    self.assertNotIn(b"unknown-credential-value", target.read_bytes())

    def test_non_tty_chat_is_single_jsonl_turn(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            stdout = TerminalBuffer(tty=False)
            stderr = TerminalBuffer(tty=False)
            model = FakeModel([response("只读结果")])
            with redirect_stdout(stdout), redirect_stderr(stderr), patch("app.cli.codeatlas.build_chat_model", return_value=model), patch("app.cli.codeatlas.sys.stdin.isatty", return_value=False):
                code = main(["--workspace", str(workspace), "--model-endpoint", "http://test", "--chat", "--prompt", "查看项目"])
            lines = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
        self.assertEqual(code, 0)
        self.assertEqual(lines[-1]["event_type"], "result")
        self.assertEqual(lines[-1]["status"], "incomplete")
        self.assertEqual(lines[-1]["turns"], 1)
        self.assertTrue(any(line["event_type"] == "chat_turn" for line in lines))
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(len(model.requests), 1)

    def test_chat_retains_history_across_tty_turns(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            stdin = TerminalBuffer(tty=True)
            stdin.write("第一问\n第二问\n")
            stdin.seek(0)
            stdout = TerminalBuffer(tty=True)
            stderr = TerminalBuffer(tty=True)
            model = FakeModel([response("第一答"), response("第二答")])
            with patch("app.cli.codeatlas.sys.stdin", stdin), redirect_stdout(stdout), redirect_stderr(stderr), patch("app.cli.codeatlas.build_chat_model", return_value=model):
                code = main(["--workspace", str(workspace), "--model-endpoint", "http://test", "--chat"])
        lines = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
        self.assertEqual(code, 0)
        self.assertEqual(lines[-1]["turns"], 2)
        self.assertEqual(len(model.requests), 2)
        self.assertEqual([item["role"] for item in model.requests[1][-3:]], ["user", "assistant", "user"])
        self.assertIn("第一答", stderr.getvalue())

    def test_chat_without_prompt_in_non_tty_is_argument_error(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            stdout = TerminalBuffer(tty=False)
            stderr = TerminalBuffer(tty=False)
            with redirect_stdout(stdout), redirect_stderr(stderr), patch("app.cli.codeatlas.sys.stdin.isatty", return_value=False), patch("app.cli.codeatlas.sys.stdin.read", return_value=""):
                code = main(["--workspace", str(workspace), "--model-endpoint", "http://test", "--chat"])
        payload = json.loads(stdout.getvalue().splitlines()[-1])
        self.assertEqual(code, 2)
        self.assertEqual(payload["outcome"], "invalid_arguments")


if __name__ == "__main__":
    unittest.main()
