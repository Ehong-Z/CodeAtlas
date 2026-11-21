import unittest
from unittest.mock import patch

from app.tui.panels import git_graph
from app.tui.state import TerminalState
from app.tui.text import cell_width
from app.tui.views import _metrics, render_view


class TuiViewTests(unittest.TestCase):
    def test_file_tree_uses_real_rows_and_selection_without_raw_json(self):
        state=TerminalState(view="files")
        state.views["files"]={"status":"ok","path":".","entries":[{"path":"app","type":"directory"},{"path":"说明.md","type":"file"}],"skipped":2}
        text=render_view("files",state,80,30,selected=1)
        self.assertIn("├── app/",text)
        self.assertIn("› └── 说明.md",text)
        self.assertNotIn('"entries"',text)
        self.assertTrue(all(cell_width(line)<=76 for line in text.splitlines()))

    def test_metrics_separates_model_spans_and_missing_char_counts(self):
        state=TerminalState()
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
        self.assertIn("* |",text)
        self.assertIn("| *",text)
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
