from copy import deepcopy
from dataclasses import asdict, replace
import json
from pathlib import Path
import tempfile
import unittest

from app.agent.plan import PLAN_EXAMPLE, PlanState, _digest
from app.agent.spec import AgentSpec
from app.agent.tasks import READ_TOOLS, RoleSpec, TaskSpec, validate_tasks


class AgentTaskTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name) / "main"
        self.other = Path(self.directory.name) / "candidate"
        for root in (self.root, self.other):
            (root / "app").mkdir(parents=True)
            (root / "tests").mkdir()
            (root / "app" / "sample.py").write_text("x = 1\n", encoding="utf-8")
        plan = PlanState()
        plan.publish(json.dumps(PLAN_EXAMPLE), reason="test", workspace=self.root, spec=AgentSpec())
        self.entry = plan.export()["versions"][-1]
        self.manifests = [{"name": name, "allowed_in_subagent": True} for name in (*READ_TOOLS, "propose_patch", "run_tests")]
        self.task = TaskSpec(
            task_id="inspect", parent_task_id="parent", goal="Find defect",
            acceptance=("Report affected code",), depends_on=(),
            role=RoleSpec("explore", "host-selected-model", ("read_file",), AgentSpec(2, 3, 2000, 0)),
            read_paths=("app",), write_paths=(), workspace=str(self.root), baseline_commit="a" * 40,
            plan_version=1, plan_digest=self.entry["digest"],
        )

    def validate(self, *tasks, **overrides):
        arguments = dict(parent_task_id="parent", plan_entry=self.entry, workspace=self.root,
                         host_budget=AgentSpec(), manifests=self.manifests)
        arguments.update(overrides)
        return validate_tasks(list(tasks or (self.task,)), **arguments)

    def writer(self, **changes):
        return replace(self.task, role=RoleSpec("code", "model", ("read_file", "propose_patch"), AgentSpec(2, 3, 2000, 0)),
                       workspace=str(self.other), write_paths=("app/sample.py",), **changes)

    def test_json_roundtrip_is_descriptive_and_detached(self):
        saved = json.loads(json.dumps(self.task.export()))
        self.assertEqual(TaskSpec.restore(saved), self.task)
        saved["role"]["tools"].append("run_command")
        self.assertEqual(self.task.role.tools, ("read_file",))
        with self.assertRaises(ValueError):
            TaskSpec.restore(saved)
        self.assertNotIn("approval", self.task.export())

    def test_read_only_task_and_separate_writer_validate(self):
        self.assertEqual(self.validate(), (self.task,))
        writer = self.writer(task_id="code", depends_on=("inspect",))
        self.assertEqual(self.validate(self.task, writer), (self.task, writer))

    def test_unknown_role_shell_recursive_tool_and_read_only_writes_denied(self):
        for name, tools in (("main", ()), ("explore", ("propose_patch",)),
                            ("code", ("run_command",)), ("code", ("spawn_agent",))):
            with self.subTest(name=name, tools=tools), self.assertRaises(ValueError):
                RoleSpec(name, "model", tools, AgentSpec())
        with self.assertRaises(ValueError):
            replace(self.task, write_paths=("app",))

    def test_disabled_or_default_subagent_tool_denied(self):
        for manifests in ([], [{"name": "read_file"}], [{"name": "read_file", "allowed_in_subagent": False}]):
            with self.subTest(manifests=manifests), self.assertRaises(ValueError):
                self.validate(manifests=manifests)

    def test_stale_plan_or_missing_plan_capability_denied(self):
        for task in (replace(self.task, plan_version=2), replace(self.task, plan_digest="0" * 64)):
            with self.assertRaises(ValueError):
                self.validate(task)
        entry = deepcopy(self.entry)
        entry["document"]["capabilities"] = []
        entry["digest"] = _digest(entry["document"])
        with self.assertRaises(ValueError):
            self.validate(replace(self.writer(), plan_digest=entry["digest"]), plan_entry=entry)

    def test_modified_plan_document_rejects_original_digest(self):
        entry = deepcopy(self.entry)
        entry["document"]["paths"].append(".")
        with self.assertRaisesRegex(ValueError, "invalid plan entry"):
            self.validate(plan_entry=entry)

    def test_same_nested_or_ancestor_write_workspace_denied(self):
        for path in (self.root, self.root / "app", self.root.parent):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.validate(replace(self.writer(), workspace=str(path)))

    def test_paths_must_fit_plan_and_read_scope(self):
        for task in (replace(self.task, read_paths=(".",)),
                     replace(self.writer(), write_paths=("tests",)),
                     replace(self.task, read_paths=("../candidate",)),
                     replace(self.task, read_paths=(".env",))):
            with self.subTest(paths=task.read_paths), self.assertRaises(ValueError):
                self.validate(task)

    def test_missing_candidate_file_denied_without_writes(self):
        (self.other / "app" / "sample.py").unlink()
        with self.assertRaises(ValueError):
            self.validate(self.writer())
        self.assertFalse((self.other / "app" / "sample.py").exists())

    def test_duplicate_cycle_external_dependency_parent_mismatch_denied(self):
        second = replace(self.task, task_id="second", depends_on=("inspect",))
        for tasks in ((self.task, self.task), (second, self.task),
                      (replace(self.task, depends_on=("external",)),),
                      (replace(self.task, parent_task_id="other"),)):
            with self.subTest(tasks=tasks), self.assertRaises(ValueError):
                self.validate(*tasks)

    def test_aggregate_budgets_not_reset_per_child(self):
        for name in asdict(AgentSpec()):
            values = asdict(self.task.role.budget)
            values[name] = asdict(AgentSpec())[name]
            first = replace(self.task, role=replace(self.task.role, budget=AgentSpec(**values)))
            second = replace(first, task_id="second")
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.validate(first, second)
        with self.assertRaises(ValueError):
            self.validate(host_budget=AgentSpec(1, 1, 100, 0))

    def test_restore_rejects_unknown_fields_malformed_types_and_policies(self):
        for field, value in (("unknown", True), ("read_paths", "app"), ("plan_version", True),
                             ("baseline_commit", None), ("candidate_commit", "HEAD"),
                             ("failure_policy", "delete"), ("approval", True)):
            data = self.task.export()
            data[field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                TaskSpec.restore(data)


if __name__ == "__main__":
    unittest.main()
