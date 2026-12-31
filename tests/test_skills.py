import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from app.agent.chat import ChatRunner
from app.agent.skills import SkillStore, skills_command
from app.tools.registry import ReadOnlyToolRegistry
from app.core.config import CodeAtlasConfig
from app.execution.backend import UnavailableBackend
from app.tui.controller import TuiController
from tests.fake_model import FakeModel


def response(content=None, calls=None):
    message = {"role": "assistant", "content": content}
    if calls:
        message["tool_calls"] = calls
    return {"choices": [{"message": message, "finish_reason": "tool_calls" if calls else "stop"}]}


class SkillTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name).resolve()
        self.workspace = self.base / "workspace"
        self.workspace.mkdir()
        self.home = self.base / "home"

    def skill(self, name="review", *, header=None, body="UNIQUE_BODY", scope="global"):
        directory = (self.home if scope == "global" else self.workspace) / ".agents" / "skills"
        path = directory / name / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("---\n" + (header or f"name: {name}\ndescription: |\n  Review changes carefully\n") + "---\n" + body, encoding="utf-8")
        return path

    def store(self):
        return SkillStore(self.workspace, home=self.home)

    def test_blank_has_no_side_effects(self):
        store = self.store()
        self.assertEqual(store.catalog(), "")
        self.assertEqual(store.tool_specs(8192, lambda value: None), [])
        self.assertFalse(self.home.exists())
        self.assertFalse((self.workspace / ".agents").exists())

    def test_metadata_only_and_snapshot_dedup(self):
        path = self.skill()
        store = self.store()
        self.assertIn("Review changes", store.catalog())
        self.assertNotIn("UNIQUE_BODY", store.catalog())
        result = store.load("review", "review task")
        path.write_text("changed", encoding="utf-8")
        self.assertIn("UNIQUE_BODY", result["content"])
        self.assertTrue(store.load("review", "again")["already_loaded"])
        store.begin_task()
        self.assertEqual(store.load("review", "new task")["content"], "changed")

    def test_manual_only_cannot_be_loaded_by_model(self):
        self.skill(header="name: review\ndescription: Review\ndisable-model-invocation: true\n")
        store = self.store()
        self.assertEqual(store.catalog(), "")
        self.assertIn("Manual only", store.listing())
        with self.assertRaises(ValueError):
            store.load("review", "model asks")
        self.assertEqual(store.load("review", "human asks", manual=True)["status"], "ok")

    def test_project_overrides_global_but_explicit_global_remains_available(self):
        self.skill()
        self.skill(scope="project")
        store = self.store()
        self.assertEqual(store.load("review", "default")["name"], "project:review")
        self.assertEqual(store.load("global:review", "explicit")["name"], "global:review")
        self.assertIn("project:review", store.catalog())
        self.assertNotIn("global:review", store.catalog())
        self.assertIn("Project override", store.listing())
        self.assertNotIn(str(self.workspace), store.listing())
        self.assertIn(str(self.workspace / ".agents" / "skills"), store.listing("review"))

    def test_manual_project_override_does_not_auto_select_global(self):
        self.skill()
        self.skill(scope="project", header="name: review\ndescription: Project review\ndisable-model-invocation: true\n")
        store = self.store()
        self.assertEqual(store.catalog(), "")
        with self.assertRaises(ValueError):
            store.load("review", "automatic")
        self.assertEqual(store.load("review", "user request", manual=True)["name"], "project:review")

    def test_default_locations_use_home_and_current_workspace(self):
        self.skill()
        self.skill(scope="project")
        with patch("app.agent.skills.Path.home", return_value=self.home):
            store = SkillStore(self.workspace)
        self.assertEqual(set(store.entries), {"global:review", "project:review"})

    def test_personal_skills_are_shared_but_project_skills_are_isolated(self):
        self.skill()
        self.skill("local", scope="project")
        other = self.base / "other"
        other.mkdir()
        store = SkillStore(other, home=self.home)
        self.assertIn("global:review", store.entries)
        self.assertNotIn("project:local", store.entries)

    def test_project_skills_take_catalog_budget_first(self):
        for index in range(10):
            name = f"global-{index}"
            self.skill(name, header=f"name: {name}\ndescription: " + "x" * 1000 + "\n")
        self.skill("local", scope="project")
        store = self.store()
        self.assertEqual(json.loads(store.catalog().split("\n", 1)[1])[0]["name"], "project:local")
        self.assertIn("global:global-9", store.listing())

    def test_more_than_previous_128_skills_remain_discoverable(self):
        for index in range(129):
            self.skill(f"skill-{index}")
        self.assertEqual(len(self.store().entries), 129)

    def test_listing_is_bounded_and_search_reaches_hidden_entries(self):
        for index in range(30):
            name = f"skill-{index:02}"
            self.skill(name, header=f"name: {name}\ndescription: |\n  First line\n  " + "long " * 100 + "\n")
        store = self.store()
        listing = store.listing()
        self.assertEqual(len(listing.splitlines()), 15)
        self.assertEqual(listing.count("global:skill-"), 12)
        self.assertIn("18 more", listing)
        self.assertIn("First line long", listing)
        self.assertNotIn(str(self.home), listing)
        self.assertNotIn("UNIQUE_BODY", listing)
        self.assertIn("global:skill-29", store.listing("29"))
        self.assertIn("No matching", store.listing("missing"))

    def test_details_and_diagnostics_are_on_demand(self):
        path = self.skill()
        self.skill("bad", header="name: wrong\ndescription: invalid\n")
        store = self.store()
        self.assertIn("Issues 1", store.listing())
        self.assertNotIn("skill skipped", store.listing())
        self.assertIn("skill skipped", store.listing("--diagnostics"))
        details = store.listing("review")
        self.assertIn(str(path), details)
        self.assertIn("/skill global:review task", details)
        self.assertNotIn("UNIQUE_BODY", details)
        with patch("app.agent.skills.SkillStore", return_value=store):
            self.assertEqual(skills_command(self.workspace, " /skills global:review "), details)
            self.assertIn("Search results", skills_command(self.workspace, "/skills CAREFULLY"))
            self.assertIsNone(skills_command(self.workspace, "/skills-other"))
            self.assertIsNone(skills_command(self.workspace, ""))

    def test_invalid_metadata_skipped_and_reported(self):
        for header in ("name: wrong\ndescription: x\n", "!!python/object:os.system {}\n", "name: review\ndescription: x\ndisable-model-invocation: nope\n", "name: review\ndescription: " + "x" * 9000 + "\n"):
            with self.subTest(header=header[:40]):
                self.skill(header=header)
                store = self.store()
                self.assertFalse(store.entries)
                self.assertTrue(store.diagnostics)

    def test_reference_scope_and_no_execution(self):
        path = self.skill()
        refs = path.parent / "references"
        refs.mkdir()
        (refs / "guide.md").write_text("reference", encoding="utf-8")
        store = self.store()
        with self.assertRaises(ValueError):
            store.read_file("review", "references/guide.md")
        store.load("review", "needed")
        self.assertEqual(store.read_file("review", "references/guide.md")["content"], "reference")
        for relative in ("../secret", "references/../SKILL.md", "references/.. /SKILL.md", "C:/references/a", "/references/a", "references/.env", "references/a:stream", "SKILL.md"):
            with self.subTest(path=relative), self.assertRaises(ValueError):
                store.read_file("review", relative)

    def test_hardlinks_denied(self):
        path = self.skill()
        os.link(path, path.parent / "copy.md")
        self.assertFalse(self.store().entries)

    def test_oversized_load_not_marked_loaded(self):
        self.skill(body="x" * 9000)
        store = self.store()
        with self.assertRaises(ValueError):
            store.load("review", "needed")
        self.assertFalse(store.loaded)

    def test_registry_uses_existing_boundary_and_progress(self):
        self.skill()
        registry = ReadOnlyToolRegistry(self.workspace, skills=self.store())
        progress = []
        with registry.bind_context(run_id="run", call_id="call", on_progress=progress.append):
            result = registry.execute("load_skill", {"name": "review", "reason": "检查变更"})
        self.assertEqual(result["status"], "ok")
        self.assertTrue(any("检查变更" in event.get("text", "") for event in progress))
        self.assertEqual(registry.execute("load_skill", {"name": "review", "reason": "", "manual": True})["status"], "denied")

    def test_existing_loop_loads_on_demand_and_preserves_history(self):
        path = self.skill()
        call = {"id": "skill-1", "type": "function", "function": {"name": "load_skill", "arguments": json.dumps({"name": "review", "reason": "review changes"})}}
        model = FakeModel([response(calls=[call]), response("done")])
        runner = ChatRunner(model=model, workspace=self.workspace, tool_registry=ReadOnlyToolRegistry(self.workspace, skills=self.store()))
        self.assertEqual(runner.ask("review changes").answer, "done")
        self.assertNotIn("UNIQUE_BODY", json.dumps(model.requests[0]))
        self.assertIn("UNIQUE_BODY", json.dumps(model.requests[1]))
        path.write_text("new source", encoding="utf-8")
        restored = ChatRunner(model=FakeModel([]), workspace=self.workspace)
        restored.restore_history(runner.messages)
        self.assertIn("UNIQUE_BODY", json.dumps(restored.messages))
        self.assertNotIn("new source", json.dumps(restored.messages))

    def test_manual_command_and_invalid_selection(self):
        self.skill(header="name: review\ndescription: Review\ndisable-model-invocation: true\n")
        model = FakeModel([response("done")])
        runner = ChatRunner(model=model, workspace=self.workspace, tool_registry=ReadOnlyToolRegistry(self.workspace, skills=self.store()))
        self.assertEqual(runner.ask("/skill review inspect changes").answer, "done")
        self.assertIn("UNIQUE_BODY", json.dumps(model.requests[0]))
        self.assertEqual(runner.ask("/skill missing task").error_code, "invalid_skill")
        self.assertEqual(len(model.requests), 1)

    def test_unrelated_task_does_not_force_skill_loading(self):
        self.skill()
        runner = ChatRunner(model=FakeModel([response("hello")]), workspace=self.workspace,
                            tool_registry=ReadOnlyToolRegistry(self.workspace, skills=self.store()))
        self.assertEqual(runner.ask("hello").answer, "hello")
        self.assertFalse(runner.tool_registry.skills.loaded)

    def test_tui_listing_needs_no_model_or_conversation(self):
        self.skill()
        factory = Mock(side_effect=AssertionError("listing must not build model"))
        controller = TuiController(self.workspace, CodeAtlasConfig(), UnavailableBackend(), model_factory=factory)
        with patch("app.agent.skills.SkillStore", return_value=self.store()):
            controller._ask("/skills")
        events = [controller.events.get_nowait(), controller.events.get_nowait()]
        self.assertIn("global:review", events[-1]["answer"])
        self.assertIsNone(controller._conversation)
        factory.assert_not_called()


if __name__ == "__main__":
    unittest.main()
