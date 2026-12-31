"""Bind one calculator acceptance session to real host callbacks."""

from copy import deepcopy
import json
from pathlib import Path
import re
from uuid import uuid4

from app.agent.chat import ChatRunner, create_chat_gate
from app.agent.conversation import ChatConversation
from app.agent.persistence import SQLiteStore
from app.agent.spec import AgentSpec
from app.agent.task_commands import TaskCommands
from app.agent.tasks import RoleSpec, TaskSpec
from app.agent.worktree import worktree_identity
from app.core.recovery_budget import RecoveryBudget
from app.execution.docker import DockerBackend
from app.execution.snapshot import capture_snapshot
from scripts.acceptance_host import AcceptanceHost


IMAGE = "sha256:ac25e5afbfdb4a94ff99cc24b0345719210133144481480bcba6085efa36a341"
PATHS = ["app/calculator.py", "tests"]
ARGUMENTS = {"paths": PATHS, "start_directory": "tests", "pattern": "test_calculator.py"}


def plan_document():
    return {
        "goal": "在独立缺陷副本完成编码、同提交测试审查和受控恢复，交付隔离集成与逆向回滚证据",
        "steps": [{"id": "candidate", "role": "main", "description": "编码后交接同一候选给测试和审查",
                   "depends_on": []}],
        "paths": list(PATHS), "capabilities": ["propose_patch", "run_tests"],
        "acceptance": ["仅修复 calculator.py 加法，原始测试不变", "测试与审查绑定同一候选及计划摘要",
                       "Docker 四项通过并确认清理", "集成和回滚另行审批、验证并持久化"],
        "risks": ["在未批准测试处中断；恢复为新尝试，须重新授权且不重放旧操作",
                  "未知费用保留，网络异常停止", "回滚恢复初始缺陷，预期三项失败，不代表功能通过",
                  "计划不授权具体补丁、Docker 或 Git 操作"],
        "budget": {"max_model_turns": 24, "max_tool_calls": 32,
                   "max_output_chars": 32000, "max_repair_attempts": 2},
    }


class BoundAcceptance:
    def __init__(self, workspace, directory, *, config, backend, raw_factory, approve, session_id=None):
        if not isinstance(backend, DockerBackend) or backend.image != IMAGE or backend.timeout_seconds != 30:
            raise ValueError("Acceptance requires the fixed trusted Docker backend.")
        self.workspace = Path(workspace).resolve()
        self.directory = Path(directory).resolve()
        self.backend, self.approve = backend, approve
        self.store = SQLiteStore(self.directory / "conversation", workspace=self.workspace)
        try:
            self.conversation = ChatConversation(store=self.store, workspace=self.workspace, session_id=session_id)
            self.runner = ChatRunner(model=None, workspace=self.workspace, spec=AgentSpec(24, 32, 32000, 2),
                plan_state=self.conversation.plan, task_batch=self.conversation.task_batch,
                on_task_change=self.conversation.save_task_batch)
            self.runner.restore_history(self.conversation.messages)
            self.runner.on_plan_change = lambda: self.conversation.save(
                messages=self.runner.messages, turns=self.conversation.turns)
            self.host = AcceptanceHost(self.workspace, self.directory, approve=self._approve)
            self.commands = TaskCommands(self.runner, self.conversation, config=config, backend=backend,
                model_factory=self.host.model_factory(raw_factory, config, self.conversation),
                approve=approve, recovery_budget=RecoveryBudget(config, self.workspace))
        except BaseException:
            self.store.close()
            raise

    def close(self):
        self.store.close()

    def _approve(self, preview):
        return self.commands._approve(preview)

    def prepare(self, worktrees, *, model_name):
        if self.conversation.task_batch is not None or self.conversation.plan.versions:
            raise ValueError("Existing session cannot be prepared again.")
        if self.conversation.session_id is None:
            raise ValueError("Persistent acceptance session required.")
        baseline = worktree_identity(self.workspace, self.workspace)[-1]
        self.runner.plan.publish(json.dumps(plan_document(), ensure_ascii=False), reason="full-chain acceptance",
                                 workspace=self.workspace, spec=self.runner.spec)
        entry = self.runner.plan.versions[-1]
        tasks = []
        for role, tools, writes, dependencies, source, repairs, goal in (
            ("code", ("read_file", "propose_patch"), ("app/calculator.py",), (), None, 1,
             "Read app/calculator.py and tests/test_calculator.py. Fix integer addition only. Do not modify tests or claim tests ran."),
            ("test", ("read_file", "run_tests"), (), ("code",), "code", 1,
             "Read candidate source and tests. Propose run_tests with paths [app/calculator.py, tests], start_directory tests, pattern test_calculator.py. Report only actual receipts."),
            ("review", ("read_file",), (), ("code", "test"), "code", 0,
             "Read the bound candidate source and tests. Review integer addition and unchanged test scope. Do not call the candidate baseline, claim unmeasured coverage, or claim to have run tests."),
        ):
            tasks.append(TaskSpec(role, self.conversation.session_id, goal, tuple(entry["document"]["acceptance"]),
                dependencies, RoleSpec(role, model_name, tools, AgentSpec(6, 8, 8000, repairs)),
                tuple(PATHS), writes, str(Path(worktrees[role]).resolve()), baseline,
                entry["version"], entry["digest"], candidate_from=source))
        result = self.commands.handle("/tasks create " + json.dumps([task.export() for task in tasks]))
        if result.error_code:
            raise ValueError(result.answer)
        self.conversation.save(messages=self.runner.messages, turns=0)
        binding = {"session_id": self.conversation.session_id, "workspace": str(self.workspace),
                   "version": entry["version"], "digest": entry["digest"], "baseline_commit": baseline,
                   "tasks": [task.export() for task in tasks], "plan": entry,
                   "status": "awaiting_plan_approval", "backend": self.backend.identity(),
                   "initial_snapshot": capture_snapshot(self.workspace, PATHS).manifest(),
                   "callbacks": {"integration_evidence": "BoundAcceptance.accept_evidence",
                                 "integration_validation": "BoundAcceptance.validate_candidate",
                                 "rollback_validation": "BoundAcceptance.validate_rollback"}}
        self.host._save("binding", binding)
        return binding

    def _check_files(self, workspace, *, rollback):
        binding = json.loads(self.host._path("binding").read_text(encoding="utf-8"))
        original = {item["path"]: item for item in binding["initial_snapshot"]["files"]}
        current = capture_snapshot(workspace, PATHS).manifest()
        observed = {item["path"]: item for item in current["files"]}
        if set(original) != set(observed):
            raise ValueError("Acceptance file set changed.")
        for name in original:
            if (rollback or name != "app/calculator.py") and original[name] != observed[name]:
                raise ValueError("Immutable acceptance file changed.")
        return current

    @staticmethod
    def _valid_result(result, *, rollback):
        if (result.get("cleanup_confirmed") is not True or type(result.get("tests_run")) is not int
                or result["tests_run"] != 4 or type(result.get("exit_code")) is not int):
            return False
        if rollback:
            return (result.get("status") == "failed" and result["exit_code"] == 1
                    and result.get("error", {}).get("code") == "test_failed"
                    and re.search(r"^FAILED \(failures=3\)\s*$", result.get("output", ""), re.MULTILINE) is not None)
        return result.get("status") == "succeeded" and result["exit_code"] == 0

    def _validate(self, target, commit, *, rollback):
        target = Path(target).resolve()
        if worktree_identity(self.workspace, target)[-1] != commit:
            raise ValueError("Validation commit changed.")
        before = self._check_files(target, rollback=rollback)
        stage = "rollback-test" if rollback else "integration-test"
        self.host._fresh(stage)
        with SQLiteStore(self.directory / (stage + "-operations"), workspace=target) as store:
            gate = create_chat_gate(target, self.backend, actor="acceptance-host", run_id=str(uuid4()), store=store)
            try:
                proposed = gate.propose_tests(deepcopy(ARGUMENTS))
                if proposed.get("status") != "awaiting_approval":
                    raise ValueError("Validation did not produce an approvable test.")
                operation_id = proposed["operation_id"]
                previews: list[dict] = []
                gate.preview(operation_id, emit=previews.append)
                if self._approve(previews[0]) is not True:
                    gate.deny(operation_id)
                    return False
                gate.confirm(operation_id)
                result = gate.execute(operation_id)
                self.host._save(stage, {"candidate_commit": commit, "workspace": str(target),
                                       "result": result, "evidence": gate.evidence()})
                return (self._valid_result(result, rollback=rollback)
                        and self._check_files(target, rollback=rollback) == before
                        and worktree_identity(self.workspace, target)[-1] == commit)
            finally:
                gate.close()

    def validate_candidate(self, target, commit):
        return self._validate(target, commit, rollback=False)

    def validate_rollback(self, target, commit):
        return self._validate(target, commit, rollback=True)

    def accept_evidence(self, task, record):
        saved = self.store.conversation_state(self.conversation.session_id)["task_batch"]["tasks"].get(task.task_id)
        if saved != record or record.get("status") != "completed":
            return False
        self._check_files(task.workspace, rollback=False)
        if task.role.name == "test":
            records = self.store.read_session(self.conversation.session_id)
            links = [event["task_operation"] for event in records["events"]
                     if isinstance(event.get("task_operation"), dict)
                     and event["task_operation"].get("workspace") == task.workspace]
            with self.conversation.task_operation_store(task.workspace, existing=True) as store:
                gate = create_chat_gate(task.workspace, self.backend, actor="acceptance-host",
                                        run_id=str(uuid4()))
                try:
                    gate.restore_evidence(store.read_session(identifier) for identifier in
                                          dict.fromkeys(link["session_id"] for link in links))
                    snapshot = capture_snapshot(task.workspace, PATHS).fingerprint
                    if not any(item["action"] == "run_tests" and item["backend"] == self.backend.identity()
                               and item["request"] == ARGUMENTS
                               and item["result"].get("snapshot_sha256") == snapshot
                               and self._valid_result(item["result"], rollback=False) for item in gate.evidence()):
                        return False
                finally:
                    gate.close()
        return self._approve({"action": "accept_integration_evidence", "task": task.export(),
                              "evidence": deepcopy(record)}) is True

    def integrate(self, target):
        batch = self.store.conversation_state(self.conversation.session_id)["task_batch"]
        return self.host.integrate(batch, writer_id="code", target=target,
                                   accept_evidence=self.accept_evidence, validate=self.validate_candidate)

    def rollback(self, target):
        return self.host.rollback(target=target,
            accept_record=lambda record: self._approve({"action": "accept_integration_record", "record": record}),
            validate=self.validate_rollback)
