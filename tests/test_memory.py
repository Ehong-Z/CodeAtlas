import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app.agent.context import model_context
from app.agent.memory import MemoryStore, memory_command
from app.agent.conversation import ChatConversation
from app.agent.persistence import SQLiteStore
from app.models.messages import ProtocolError, checked_messages


class MemoryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.memory = MemoryStore(self.workspace, root=self.root / "user-data")
        patcher = patch("app.core.workspace_lock.ownership_root", return_value=self.root / "locks")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_commands_only_write_on_explicit_request(self):
        with patch("app.agent.memory.MemoryStore", return_value=self.memory):
            self.assertIsNone(memory_command(self.workspace, "remember this task"))
            self.assertFalse(self.memory.root.exists())
            memory_command(self.workspace, "/remember project preference")
            memory_command(self.workspace, "/remember-global global preference")
            self.assertIn("project preference", memory_command(self.workspace, "/memory project"))
            memory_command(self.workspace, "/forget project preference")
            self.assertNotIn("project preference", self.memory.context())
            self.assertIn("global preference", self.memory.context())

    def test_new_install_does_not_create_memory_or_insert_examples(self):
        self.assertEqual(self.memory.context(), "")
        self.assertFalse(self.memory.root.exists())

    def test_explicit_write_deduplicates_and_forget_matches_whole_entry(self):
        for _ in range(2):
            self.memory.update("使用中文解释修改原因")
        path = self.memory.project / "MEMORY.md"
        self.assertEqual(path.read_text("utf-8").count("使用中文解释修改原因"), 1)
        with self.assertRaises(ValueError):
            self.memory.update("使用中文", forget=True)
        self.memory.update("使用中文解释修改原因", forget=True)
        self.assertNotIn("使用中文解释修改原因", self.memory.context())

    def test_projects_are_isolated_but_global_preferences_are_shared(self):
        other = self.root / "other" / "workspace"
        other.mkdir(parents=True)
        second = MemoryStore(other, root=self.memory.root)
        self.memory.update("本项目采用 SQLite")
        self.memory.update("回答用中文", scope="global")
        self.assertNotIn("SQLite", second.context())
        self.assertIn("回答用中文", second.context())
        self.assertIn("SQLite", self.memory.context())

    def test_secrets_inside_workspace_and_links_are_rejected(self):
        with self.assertRaises(ValueError):
            MemoryStore(self.workspace, root=self.workspace / "memory")
        with self.assertRaises(ValueError):
            self.memory.update("api_key=must-not-store-this")
        self.memory.update("有效记忆")
        path = self.memory.project / "MEMORY.md"
        import os
        os.link(path, path.with_name("alias.md"))
        with self.assertRaises(ValueError):
            self.memory.context()

    def test_search_only_returns_matching_entries_and_keeps_ids(self):
        self.memory.update("测试使用 pytest")
        self.memory.update("回答使用中文")
        all_entries = self.memory.read(listing=True)
        result = self.memory.read(query="PYTEST", listing=True)
        self.assertIn("测试使用 pytest", result)
        self.assertNotIn("回答使用中文", result)
        self.assertIn(result.splitlines()[1], all_entries)
        self.assertNotIn("#", self.memory.context())

    def test_numbered_deletion_is_stable_and_scoped(self):
        self.memory.update("保留项目记忆")
        self.memory.update("待删除记忆")
        self.memory.update("通用偏好", scope="global")
        identifier = self.memory.read(query="待删除", listing=True).splitlines()[1].split()[0]
        self.memory.update("新增项目记忆")
        with self.assertRaises(ValueError):
            self.memory.update(identifier, forget=True, scope="global")
        with patch("app.agent.memory.MemoryStore", return_value=self.memory):
            result = memory_command(self.workspace, "/forget " + identifier)
        self.assertIn("待删除记忆", result)
        self.assertNotIn("待删除记忆", self.memory.context())
        self.assertIn("保留项目记忆", self.memory.context())
        with self.assertRaises(ValueError):
            self.memory.update(identifier, forget=True)

    def test_save_feedback_and_duplicate_do_not_rewrite_file(self):
        with patch("app.agent.memory.MemoryStore", return_value=self.memory):
            self.assertEqual(memory_command(self.workspace, "/remember 回答使用中文"), "Remembered: 回答使用中文")
            with patch("app.agent.memory.tempfile.mkstemp", side_effect=AssertionError("duplicate must not write")):
                self.assertEqual(memory_command(self.workspace, "/remember 回答使用中文"), "Memory already exists: 回答使用中文")

    def test_topic_search_returns_matching_lines_without_delete_ids(self):
        path = self.memory.directory("project")
        path.mkdir(parents=True)
        (path / "notes.md").write_text("# 笔记\n测试使用 pytest\n无关内容\n", encoding="utf-8")
        result = self.memory.read(query="pytest", listing=True)
        self.assertIn("[project/notes.md]", result)
        self.assertIn("测试使用 pytest", result)
        self.assertNotIn("无关内容", result)
        self.assertFalse(result.splitlines()[1].startswith("#"))

    def test_context_compacts_without_mutating_or_orphaning_tool_results(self):
        messages = [{"role": "system", "content": "系统规则"}]
        for index in range(20):
            messages += [{"role": "user", "content": f"任务 {index} " + "x" * 500},
                         {"role": "assistant", "content": None, "tool_calls": [{"id": f"call-{index}", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]},
                         {"role": "tool", "tool_call_id": f"call-{index}", "content": "y" * 500},
                         {"role": "assistant", "content": "观察结果"}]
        messages.append({"role": "user", "content": "当前任务"})
        before = copy.deepcopy(messages)
        request = model_context(messages, memory="偏好：中文", max_chars=6000)
        self.assertEqual(messages, before)
        self.assertEqual(request[-1]["content"], "当前任务")
        self.assertLessEqual(len(json.dumps(request, ensure_ascii=False)), 6000)
        self.assertIn("Earlier conversation excerpts", str(request))
        self.assertIn("偏好：中文", str(request))
        checked_messages(request)

    def test_oversized_current_task_fails_without_truncating_it(self):
        with self.assertRaises(ProtocolError):
            model_context([{"role": "system", "content": "规则"}, {"role": "user", "content": "x" * 9000}], max_chars=3000)

    def test_english_summary_marker_respects_character_budget(self):
        from app.agent.context import summarize
        messages = [{"role": "user", "content": "x" * 200}] * 40
        for budget in (1, 51, 52, 53, 64, 6000):
            with self.subTest(budget=budget):
                result = summarize(messages, max_chars=budget)
                self.assertLessEqual(len(result), budget)
                self.assertNotIn("中间摘录", result)

    def test_sqlite_keeps_full_history_and_a_separate_summary(self):
        messages = [{"role": "system", "content": "规则"}]
        for _ in range(30):
            messages += [{"role": "user", "content": "目标" + "x" * 1000}, {"role": "assistant", "content": "观察结果" + "y" * 1000}]
        with SQLiteStore(self.root / "state", workspace=self.workspace) as store:
            conversation = ChatConversation(store=store, workspace=self.workspace)
            conversation.save(messages=messages, turns=30)
            saved = store.read_session(conversation.session_id)["session"]["conversation"]
            self.assertEqual(saved["messages"], messages)
            self.assertLessEqual(len(saved["summary"]), 6000)
            self.assertLess(len(model_context(messages)), len(messages))
            resumed = ChatConversation(store=store, workspace=self.workspace, session_id=conversation.session_id)
            self.assertEqual(resumed.messages, messages)
