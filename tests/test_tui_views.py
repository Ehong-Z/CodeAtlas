import unittest
from unittest.mock import patch

from app.tui.panels import git_graph, sessions_panel
from app.tui.state import Entry, TerminalState
from app.tui.text import cell_width
from app.tui.views import COMMANDS, _metrics, approval_summary, render_view, transcript


class TuiViewTests(unittest.TestCase):
    def test_commands_and_help_share_deduplicated_common_first_order(self):
        expected = [
            "/settings", "/model", "/reasoning", "/new", "/queue", "/memory", "/remember", "/forget", "/skills", "/skill", "/remember-global", "/forget-global", "/sessions", "/resume", "/cleanup-container", "/files",
            "/git", "/run", "/status", "/help", "/exit", "/file", "/session",
            "/tools", "/requests", "/metrics", "/explain",
            "/resolve", "/approve", "/deny", "/motion",
        ]
        self.assertEqual([command for command, _ in COMMANDS], expected)
        text = render_view("help", TerminalState(view="help"), 160, 40)
        self.assertEqual([line.split()[0] for line in text.splitlines() if line.startswith("/")], expected)
        for command in ("/thinking", "/view", "/recover"):
            self.assertNotIn(command, text)

    def test_conversation_blocks_wrap_chinese_and_keep_real_tool_failures(self):
        state = TerminalState(entries=[Entry("user", "检查中文工作区" * 16),
            Entry("tool", "read_file", key="t", status="error", duration_ms=42),
            Entry("assistant", "读取失败，请检查路径。")])
        text = transcript(state, 79)
        self.assertIn("❯ 检查中文工作区", text)
        self.assertIn("● 读取失败，请检查路径。", text)
        self.assertIn("! read_file  error · 42ms", text)
        self.assertNotIn("┃", text)
        self.assertTrue(all(cell_width(line) <= 75 for line in text.splitlines()))

    def test_compact_sessions_fit_titles_and_keep_full_ids_in_details_only(self):
        session_id = "12345678-1234-1234-1234-123456789abc"
        data = {"status": "ok", "sessions": [
            {"session_id": session_id, "status": "completed", "updated_at": 0,
             "web_metadata": {"title": "修复\n中文界面" * 20}},
            {"session_id": session_id, "status": "running"}]}
        for width in (40, 76, 116):
            text = sessions_panel(data, width=width)
            items = [line for line in text.splitlines() if line.startswith(("› ", "  "))]
            self.assertEqual(len(items), 2)
            self.assertTrue(all(cell_width(line) <= width for line in items))
            self.assertIn("修复 中文", items[0])
            self.assertIn("聊天会话", items[1])
            self.assertNotIn(session_id, text)
        self.assertIn("暂无已保存会话", sessions_panel({"status": "ok", "sessions": []}))
        self.assertIn("正在读取", sessions_panel(None))

    def test_compact_tools_keep_failures_and_expanded_details(self):
        state = TerminalState(entries=[
            Entry("tool", "read_file", key="a", status="ok"),
            Entry("tool", "read_file", key="b", status="ok"),
            Entry("tool", "read_file", key="c", status="error")])
        state.expanded.add("c")
        state.details["c"] = {"tool_result": {"text": "路径不存在"}}
        text = transcript(state)
        self.assertIn("连续 2 次", text)
        self.assertIn("! read_file  error", text)
        self.assertIn("路径不存在", text)

    def test_mixed_completed_tools_sum_only_recorded_durations_and_keep_boundaries(self):
        state = TerminalState(entries=[
            Entry("tool", "read_file", key="a", status="ok", duration_ms=400),
            Entry("tool", "search_text", key="b", status="succeeded", duration_ms=700),
            Entry("tool", "git_status", key="c", status="ok", duration_ms=90),
            Entry("tool", "run_tests", key="d", status="failed", duration_ms=100),
            Entry("tool", "read_file", key="e", status="running")])
        state.expanded.update({"c", "d"})
        state.details["c"] = {"tool_result": {"text": "保留已展开结果"}}
        text = transcript(state)
        self.assertIn("已完成 2 个动作 · 累计 1.1s", text)
        self.assertIn("read_file / search_text", text)
        self.assertIn("保留已展开结果", text)
        self.assertIn("! run_tests  failed", text)
        self.assertIn("· read_file  running", text)
        self.assertEqual(transcript(state), text)
        state.entries[1].duration_ms = None
        self.assertIn("已记录 0.4s", transcript(state))
        self.assertNotIn("累计", transcript(state))
        state.entries.insert(1, Entry("assistant", "工具之间的回答"))
        self.assertNotIn("已完成 2 个动作", transcript(state))
        self.assertTrue(all(cell_width(line) <= 36 for line in render_view("chat", state, 40).splitlines()))

    def test_approval_summary_counts_real_diff_hunks_including_header_like_content(self):
        import difflib
        diff = "".join(difflib.unified_diff(
            ["--old\n", "keep\n", "old\n"], ["++new\n", "keep\n", "new\n", "extra\n"],
            fromfile="a/app.py", tofile="b/app.py"))
        diff += "".join(difflib.unified_diff(
            ["x\n"], ["y\n"], fromfile="a/中文.py", tofile="b/中文.py", n=0))
        text = approval_summary({"operation": {"action": "apply_patch"}, "diff": diff,
            "effects": {"workspace_modified": True, "execution": False}})
        self.assertIn("2 个文件 · +4 −3", text)
        self.assertIn("修改工作区", text)
        self.assertNotIn("容器", text)
        self.assertIn("影响范围未记录", approval_summary({"operation": {"action": "apply_patch"}}))
        text = approval_summary({"operation": {"action": "run_tests"},
            "manifest": {"files": [{"path": "app.py"}, {"path": "tests/test_app.py"}]},
            "effects": {"workspace_modified": False, "execution": "untrusted_python_tests_in_container", "network": "none"}})
        self.assertIn("2 个快照文件", text)
        self.assertIn("容器内执行测试 · 无网络", text)
        self.assertNotIn("2 个测试", text)

    def test_file_tree_uses_real_rows_and_selection_without_raw_json(self):
        state=TerminalState(view="files")
        state.views["files"]={"status":"ok","path":".","entries":[{"path":"app","type":"directory"},{"path":"说明.md","type":"file"}],"skipped":2}
        text=render_view("files",state,80,30,selected=1)
        self.assertIn("├── app/",text)
        self.assertIn("› └── 说明.md",text)
        self.assertNotIn('"entries"',text)
        self.assertTrue(all(cell_width(line)<=76 for line in text.splitlines()))

    def test_metrics_separates_model_spans_and_missing_char_counts(self):
        state=TerminalState(metrics_expanded=True)
        state.events.extend([
            {"type":"model_sample","turn_id":"a","span_id":"m1","duration_ms":100,"delta_chars":10},
            {"type":"model_sample","turn_id":"a","span_id":"m1","duration_ms":200,"delta_chars":10},
            {"type":"model_sample","turn_id":"a","span_id":"m2","duration_ms":100,"delta_chars":20},
            {"type":"model_sample","turn_id":"b","span_id":"m3","duration_ms":100},
        ])
        with patch("app.tui.views.line_chart",return_value="chart") as chart:
            _metrics(state,80)
        self.assertEqual(chart.call_args.args[0],[100,100,None,200,None,None])

    def test_trace_waterfall_uses_actual_start_offsets_and_unknown_endpoints(self):
        state=TerminalState(view="explain",argument="trace")
        state.events.extend([
            {"type":"model_started","turn_id":"a","span_id":"m","turn_duration_ms":0},
            {"type":"model_finished","turn_id":"a","span_id":"m","duration_ms":100,"turn_duration_ms":100},
            {"type":"tool_started","turn_id":"a","span_id":"t","turn_duration_ms":150},
            {"type":"tool_finished","turn_id":"a","span_id":"t","duration_ms":50,"turn_duration_ms":200},
            {"type":"process_started","turn_id":"a","span_id":"p","turn_duration_ms":200},
        ])
        text=render_view("explain",state,120,40)
        bars=[line for line in text.splitlines() if line.startswith("  |")]
        self.assertEqual(bars[0].index("#"),3)
        self.assertGreater(bars[1].index("#"),bars[0].index("#"))
        self.assertIn("+150ms",text)
        self.assertIn("未记录终点 / 结果未知",text)

    def test_git_merge_lanes_follow_real_parents_and_mark_cutoff(self):
        def commit(oid,parents):
            return {"oid":oid*40,"parents":[parent*40 for parent in parents],"subject":oid}
        text="\n".join(git_graph([commit("a",["b","c"]),commit("b",["d"]),commit("c",["d"]),commit("d",["e"])]))
        self.assertIn("○ │",text)
        self.assertIn("│ ○",text)
        self.assertIn("◎",text)
        self.assertIn("│─╮",text)
        self.assertIn("│─╯",text)
        self.assertIn("界限外父提交：eeeeeeeeee",text)
        self.assertEqual(sum("  " + oid*10 in line for line in text.splitlines() for oid in "abcd"),4)

    def test_conflict_metadata_does_not_claim_empty_content(self):
        state=TerminalState(view="git",argument="conflicts")
        state.views["git:conflicts"]={"status":"ok","files":[{"path":"a.py","stages":{"base":{"object_id":"a"},"ours":{"content":"ours"},"theirs":{"content":"theirs"}}}]}
        text=render_view("git",state,120,40)
        self.assertIn("内容尚不可用",text)
        self.assertIn("BASE",text)
        self.assertIn("OURS",text)
        self.assertIn("THEIRS",text)
        self.assertTrue(all(cell_width(line)<=116 for line in text.splitlines()))

    def test_model_configuration_and_actual_backend_result_remain_distinct(self):
        state=TerminalState(view="status")
        state.views.update(model_name="configured-model",model_configured=True)
        text=render_view("status",state,80,30)
        self.assertIn("已配置",text)
        self.assertIn("未检测",text)
        state.argument="check"
        state.views["status:check"]={"status":"unavailable","checked":True,"execution_enabled":False}
        text=render_view("status",state,80,30)
        self.assertIn("实际检测结果",text)
        self.assertIn("unavailable",text)


if __name__=="__main__":
    unittest.main()
