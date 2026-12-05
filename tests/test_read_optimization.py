from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from app.agent.conversation import ChatConversation
from app.agent.persistence import SQLiteStore
from app.core.config import CodeAtlasConfig
from app.execution.backend import UnavailableBackend
from app.tools.filesystem import SKIPPED_DIRECTORY_NAMES
from app.tools.search import resolve_workspace_path, search_text
from app.tui.controller import TuiController
from app.tui.inspection import _bounded


class ReadOptimizationTests(unittest.TestCase):
    def test_generated_projection_preserves_prefix_limits_and_input(self):
        for container in (list, tuple, dict):
            for count in (0, 1, 63, 64, 65, 99, 100, 101, 1000):
                for limit in (1, 3, 100):
                    for text_limit in (4, 5):
                        with self.subTest(container=container, count=count, limit=limit, text_limit=text_limit):
                            value = dict.fromkeys((str(index) for index in range(count)), "abcde") if container is dict else container(["abcde"] * count)
                            original = deepcopy(value)
                            maximum = 64 if container is dict else limit
                            expected = {str(index): "abcde"[:text_limit] for index in range(min(count, maximum))} if container is dict else ["abcde"[:text_limit]] * min(count, maximum)
                            projected, truncated = _bounded(value, item_limit=limit, text_limit=text_limit)
                            self.assertEqual(projected, expected)
                            self.assertEqual(truncated, count > maximum or count > 0 and text_limit < 5)
                            self.assertEqual(value, original)

    def test_projection_never_visits_discarded_container_tail(self):
        class PrefixList(list):
            def __iter__(self):
                for index, value in enumerate(super().__iter__()):
                    if index >= 3:
                        raise AssertionError("discarded list tail visited")
                    yield value

        class PrefixDict(dict):
            def items(self):
                for index, pair in enumerate(super().items()):
                    if index >= 64:
                        raise AssertionError("discarded dict tail visited")
                    yield pair

        for value, expected in ((PrefixList(range(1000)), [0, 1, 2]), (PrefixDict.fromkeys(range(1000), None), {str(index): None for index in range(64)})):
            with self.subTest(container=type(value)):
                self.assertEqual(_bounded(value, item_limit=3), (expected, True))

    def test_nested_projection_propagates_truncation_and_depth_limit(self):
        value = {"key" * 50: ("abcdef", {"unsupported": object()})}
        self.assertEqual(_bounded(value, text_limit=3), ({("key" * 50)[:128]: ["abc", {"unsupported": "<unsupported>"}]}, True))
        for depth in (9, 10, 11):
            value = "leaf"
            for _ in range(depth):
                value = [value]
            projected, truncated = _bounded(value)
            for _ in range(min(depth, 10)):
                projected = projected[0]
            self.assertEqual(projected, "leaf" if depth < 10 else "<omitted>")
            self.assertEqual(truncated, depth >= 10)

    def test_search_filters_ignored_directories_before_path_resolution(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "ordinary.txt").write_text("needle\n", encoding="utf-8")
            for name in sorted(SKIPPED_DIRECTORY_NAMES):
                skipped = root / name.upper()
                skipped.mkdir()
                (skipped / "private.txt").write_text("needle\n", encoding="utf-8")
            with patch("app.tools.search.resolve_workspace_path", wraps=resolve_workspace_path) as resolve:
                result = search_text(root, "needle")
            self.assertEqual(result["status"], "ok")
            self.assertEqual([item["path"] for item in result["matches"]], ["ordinary.txt"])
            self.assertEqual(result["files_scanned"], 1)
            self.assertEqual(result["scanned_entries"], len(SKIPPED_DIRECTORY_NAMES) + 2)
            self.assertFalse(result["truncated"])
            self.assertEqual(resolve.call_count, 2)
            for name in SKIPPED_DIRECTORY_NAMES:
                self.assertEqual(search_text(root, "needle", name.upper())["status"], "denied")

    def test_resume_uses_metadata_and_preserves_generated_statuses_without_execution(self):
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            workspace = parent / "workspace"
            workspace.mkdir()
            with SQLiteStore(parent / "state", workspace=workspace) as store:
                conversation = ChatConversation(store=store, workspace=workspace)
                model_factory = Mock(side_effect=AssertionError("resume requested a model"))
                controller = TuiController(workspace, CodeAtlasConfig(), UnavailableBackend(), store=store, model_factory=model_factory)
                with patch.object(store, "read_session_page", side_effect=AssertionError("resume loaded audit previews")), patch.object(store, "task_state", wraps=store.task_state) as metadata:
                    for status in ("running", "completed", "failed", "cancelled", "unknown", "conflict"):
                        with self.subTest(status=status):
                            conversation.save(messages=conversation.messages, turns=1, status=status)
                            controller._initialize(conversation.session_id)
                            event = controller.drain()[0]
                            self.assertEqual(event["status"], "incomplete" if status == "running" else status)
                            self.assertEqual(event["session_id"], conversation.session_id)
                            self.assertEqual(event["turns"], 1)
                            self.assertEqual(controller._blocked, status in {"unknown", "conflict"})
                self.assertEqual(metadata.call_count, 6)
                model_factory.assert_not_called()


if __name__ == "__main__":
    unittest.main()
