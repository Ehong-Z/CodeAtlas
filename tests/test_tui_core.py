import tempfile
import time
import unittest
from pathlib import Path

from app.core.config import CodeAtlasConfig
from app.execution.backend import UnavailableBackend
from app.runtime.model import FakeModel


def response(text):
    return {"choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}]}


class TuiCoreTests(unittest.TestCase):
    def test_streamed_turn_uses_worker_and_keeps_terminal_output_silent(self):
        from app.tui.controller import TuiController
        from app.tui.state import TerminalState
        with tempfile.TemporaryDirectory() as directory:
            controller = TuiController(Path(directory), CodeAtlasConfig(), UnavailableBackend(), model_factory=lambda: FakeModel([response("实际结果")]))
            state = TerminalState()
            controller.start()
            self.assertTrue(controller.submit("查看项目"))
            self.assertFalse(controller.submit("不能排队"))
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                for event in controller.drain():
                    state.apply(event)
                if state.turns == 1:
                    break
                time.sleep(.01)
            controller.shutdown(wait=True)
            self.assertEqual(state.turns, 1)
            self.assertFalse(state.busy)
            self.assertIn("实际结果", "\n".join(entry.text for entry in state.entries))
            self.assertEqual(state.final_payload()["status"], "incomplete")

    def test_unicode_layout_and_untrusted_terminal_control_sequences(self):
        from app.tui.text import cell_width, fit, safe_text
        self.assertEqual(cell_width("罗盘abc"), 7)
        self.assertEqual(cell_width(fit("中文路径abcdef", 8)), 8)
        self.assertNotIn("\x1b", safe_text("hello\x1b[2J\x1b]52;c;bad\x07end"))
        self.assertIn("end", safe_text("hello\x1b[2Jend"))

    def test_unknown_and_missing_samples_never_become_success_or_zero(self):
        from app.tui.state import TerminalState
        from app.tui.views import render_view
        state = TerminalState()
        state.apply({"type": "turn_completed", "status": "unknown", "turns": 1, "error_code": "cleanup_unconfirmed"})
        self.assertEqual(state.final_payload()["status"], "unknown")
        self.assertIn("暂无", render_view("metrics", state, 80, 30))


if __name__ == "__main__":
    unittest.main()
