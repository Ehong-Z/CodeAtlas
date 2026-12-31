import argparse
from contextlib import ExitStack
import os
from pathlib import Path
import sys
from uuid import uuid4

from app.core.config import MODEL_PROTOCOLS, MODEL_REASONING_EFFORTS, environment_value, load_cli_settings
from app.core.paths import default_config_path
from app.execution.backend import UnavailableBackend
from app.execution.docker import DockerBackend
from app.execution.local import LocalBackend
from app.execution.gate import ExecutionGate
from app.execution.snapshot import SnapshotError
from app.agent.persistence import PersistenceError, SQLiteStore, validate_state_directory
from app.core.workspace_lock import WorkspaceBusyError, WorkspaceWriteLease
from app.core.workspace_recovery import WorkspaceRecoveryError, WorkspaceRecoveryRegistry
from app.agent.recovery import RecoveryManager
from app.agent.session import SessionRecord
from app.agent.spec import AgentSpec
from app.agent.completion import build_completion_report
from app.models.messages import decode_arguments
from app.agent.chat import ChatRunner, create_chat_gate
from app.agent.conversation import ChatConversation, ConversationError
from app.agent.memory import MemoryStore, memory_command
from app.agent.skills import skills_command
from app.models.redaction import redact_value, redaction_secrets
from app.cli.model_settings import ModelSettingsSession
from app.core.model_settings import same_model_identity
from app.core.recovery_budget import recovery_budget_for
from app.tools.registry import ReadOnlyToolRegistry
from app.tools.controlled import ControlledToolRegistry
from app.tools.chat import ChatToolRegistry
from app.policy.approvals import ApprovalConflict
from app.policy.authorization import AuthorizationContext, AuthorizationError
from app.cli.contract import APPROVAL_EXIT_CODE, COMMANDS, EXIT_CODES, emit, invocation, result_exit_code
from app.cli.progress import ProgressRenderer


class CliArgumentError(ValueError):
    pass


def _stream_is_tty(stream):
    try:
        return bool(stream.isatty())
    except (OSError, ValueError, AttributeError):
        return False


class ContractArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise CliArgumentError(message)


def build_parser(*, contract_errors=False):
    from app.core.version import build_info

    parser_type = ContractArgumentParser if contract_errors else argparse.ArgumentParser
    parser = parser_type(prog="codeatlas", description="CodeAtlas local coding agent", allow_abbrev=False)
    parser.add_argument("--version", action="version", version=f"CodeAtlas {build_info()['version']}")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Inspect local environment and execution configuration")
    mode.add_argument("--chat", action="store_true", help="Start chat; writes and isolated tests require per-operation approval")
    mode.add_argument("--tui", action="store_true", help="Start TUI; stdin, stdout and stderr must be terminals")
    mode.add_argument("--list", dest="list_path", metavar="PATH", help="List workspace files")
    mode.add_argument("--read", dest="read_path", metavar="PATH", help="Read a UTF-8 text file")
    mode.add_argument("--search", dest="search_query", metavar="TEXT", help="Search workspace text")
    mode.add_argument("--git-status", action="store_true", help="Inspect workspace Git status")
    mode.add_argument("--git-diff", action="store_true", help="Inspect filtered staged and working tree diffs")
    mode.add_argument("--rules", dest="rules_path", metavar="PATH", help="Load scoped AGENTS.md rules")
    mode.add_argument("--backend-check", action="store_true", help="Probe isolation backend without executing repository code")
    mode.add_argument("--run-tests", nargs="+", metavar="PATH", help="Preview isolated tests; execution requires local interactive approval")
    mode.add_argument("--patch", dest="patch_file", metavar="JSON_FILE", help="Preview a structured patch; applying requires interactive approval")
    mode.add_argument("--inspect", dest="inspect_session", metavar="SESSION_ID", help="Inspect persisted session evidence without resuming")
    mode.add_argument("--logs", dest="logs_session", metavar="SESSION_ID", help="Read persisted execution logs")
    mode.add_argument("--sessions", action="store_true", help="List persisted workspace sessions")
    mode.add_argument("--memory", metavar="COMMAND", help="Memory: /memory, /remember text, /forget #id or full text; -global selects global memory")
    mode.add_argument("--resume", dest="resume_session", metavar="SESSION_ID", help="Verify and resume a session without replaying side effects")
    mode.add_argument("--reconcile", nargs=2, metavar=("SESSION_ID", "OPERATION_ID"), help="Reconcile unknown operations without replay")
    mode.add_argument("--cleanup-container", nargs=2, metavar=("SESSION_ID", "OPERATION_ID"), help="Preview registered leftover containers; cleanup requires exact confirmation")
    parser.add_argument("--confirm-cleanup", metavar="TOKEN", help="Confirm cleanup for the exact previewed container; no operation replay")
    parser.add_argument("--verify-paths", nargs="+", metavar="PATH", help="After patch approval, separately approve isolated tests for selected paths")
    parser.add_argument("--workspace", help="Workspace directory (default: current directory)")
    parser.add_argument("--config", metavar="TOML_FILE", help="User TOML configuration file")
    parser.add_argument("--state-dir", metavar="PATH", help="Optional SQLite state directory outside workspace")
    parser.add_argument("--recovery-budget-file", metavar="JSON_FILE", help="Shared recovery cost ledger outside workspace; retain original and unknown reservations")
    parser.add_argument("--persist", action=argparse.BooleanOptionalAction, default=None, help="Use workspace-specific storage; --no-persist uses memory")
    parser.add_argument("--model-endpoint", help="Model endpoint; configuration does not initiate requests")
    parser.add_argument("--configure-model", action="store_true", help="Configure model and system credentials interactively, then start chat")
    parser.add_argument("--model-protocol", choices=sorted(MODEL_PROTOCOLS), help="Model API protocol (default: openai_chat)")
    parser.add_argument("--model-name", help="Model name")
    parser.add_argument("--model-reasoning-effort", choices=sorted(MODEL_REASONING_EFFORTS), help="Optional reasoning effort (default: server setting)")
    parser.add_argument("--model-timeout-seconds", type=float, help="Model request timeout budget")
    parser.add_argument("--max-model-turns", type=int, help="Model call budget")
    parser.add_argument("--max-tool-calls", type=int, help="Tool call budget")
    parser.add_argument("--max-output-chars", type=int, help="Output character budget")
    parser.add_argument("--sandbox-image-id", help="Full trusted local Docker image ID")
    parser.add_argument("--execution-mode", choices=("disabled", "local", "docker"), help="Local commands require individual approval; default disabled or existing Docker configuration")
    parser.add_argument("--powershell-executable", help="Absolute path to trusted PowerShell 7")
    parser.add_argument("--docker-executable", help="Absolute path to trusted Docker launcher outside workspace")
    parser.add_argument("--non-interactive", action="store_true", help="Preview only; never prompt for or approve side effects")
    parser.add_argument("--path", help="Relative search path (default: .)")
    parser.add_argument("--test-start", help="Test discovery directory in snapshot (default: tests)")
    parser.add_argument("--test-pattern", help="Test file pattern (default: test*.py)")
    parser.add_argument("--log-type", help="Filter log event type")
    parser.add_argument("--log-limit", type=int, default=100, help="Log result limit (default: 100)")
    parser.add_argument("--prompt", dest="chat_prompt", help="One-shot prompt for noninteractive chat")
    return parser


def build_chat_model(config, *, api_key=None):
    """Create the configured model adapter without enabling implicit network use."""
    if not config.model_endpoint:
        raise ValueError("CODEATLAS_MODEL_ENDPOINT")
    from app.models import model as runtime_model

    if config.model_protocol == "openai_chat":
        adapter = getattr(runtime_model, "OpenAICompatibleModel", None)
    else:
        from app.models.model_factory import model_adapter_type
        adapter = model_adapter_type(config.model_protocol)
    if adapter is None:
        raise ValueError("Model adapter not installed.")
    return adapter(config.model_endpoint, config.model_name, timeout_seconds=config.model_timeout_seconds, reasoning_effort=config.model_reasoning_effort, api_key=api_key)


def chat_command(args, workspace, config, *, backend=None, store=None, session_id=None):
    with ExitStack() as redaction:
        return _chat_command(args, workspace, config, backend=backend, store=store, session_id=session_id, redaction=redaction)


def _chat_command(args, workspace, config, *, backend=None, store=None, session_id=None, redaction):
    interactive = all(_stream_is_tty(stream) for stream in (sys.stdin, sys.stdout, sys.stderr)) and not args.non_interactive
    selected = getattr(args, "settings", None)
    settings = ModelSettingsSession(config, getattr(args, "model_config_path", None), sources=selected.sources if selected else {})
    redaction.enter_context(redaction_secrets(*settings.secrets))
    if args.configure_model and not settings.configure():
        emit({"status": "cancelled", "turns": 0}, command="chat", cli_exit_code=1)
        return 1
    redaction.enter_context(redaction_secrets(*settings.secrets))
    config = settings.config
    try:
        model = settings.build_model()
    except (ValueError, OSError) as error:
        if interactive and not config.model_endpoint and settings.configure():
            config = settings.config
            redaction.enter_context(redaction_secrets(*settings.secrets))
            model = settings.build_model()
        else:
            emit({"status": "error", "error": {"code": "model_not_configured", "message": str(error)}}, command="chat", cli_exit_code=2)
            return 2
    prompts = []
    if not interactive:
        prompt = args.chat_prompt
        if prompt is None:
            prompt = sys.stdin.read()
        if isinstance(prompt, str) and prompt.strip():
            prompts = [prompt.strip()]
        else:
            emit({"status": "error", "error": {"code": "invalid_arguments", "message": "Noninteractive chat requires --prompt or stdin."}}, command="chat", cli_exit_code=2)
            return 2
    try:
        conversation = ChatConversation(store=store, workspace=workspace, session_id=session_id)
    except ConversationError as error:
        status = "conflict" if error.code == "workspace_changed" else "incomplete" if error.code == "snapshot_unavailable" else "unknown" if error.code == "operation_outcome_unknown" else "error"
        code = 1 if status in {"conflict", "incomplete", "unknown"} else 2
        emit({"status": status, "session_id": session_id, "error": {"code": error.code, "message": str(error)}, "replayed": False}, command="chat", cli_exit_code=code)
        return code

    def on_event(event):
        event = redact_value(event)
        conversation.append_event(event)
        emit({"status": event.get("status", "progress"), **event}, command="chat", session_id=conversation.session_id, event_type="chat_event")

    runner = ChatRunner(
        model=model,
        workspace=workspace,
        spec=AgentSpec.from_config(config),
        on_event=on_event,
        approval_handler=lambda preview: local_approval(preview, command="chat", non_interactive=not interactive),
        memory=MemoryStore(workspace),
        plan_state=conversation.plan,
        task_batch=conversation.task_batch,
        on_task_change=conversation.save_task_batch,
    )
    runner.restore_history(conversation.messages)
    runner.on_plan_change = lambda: conversation.save(messages=runner.messages, turns=conversation.turns)
    status = "incomplete"
    turns = conversation.turns
    turn = None
    gate = None
    try:
        while True:
            if interactive:
                print("you> ", file=sys.stderr, end="", flush=True)
                line = sys.stdin.readline()
                if line == "":
                    break
                if not line.strip():
                    continue
                prompt = line.rstrip("\r\n")
                memory_result = skills_command(workspace, prompt)
                if memory_result is None:
                    memory_result = memory_command(workspace, prompt)
                if memory_result is not None:
                    print(memory_result, file=sys.stderr)
                    continue
                command, _, argument = prompt.strip().partition(" ")
                if command in {"/settings", "/reasoning"}:
                    configured = settings.configure() if command == "/settings" else settings.configure_reasoning(argument.strip() or None)
                    if configured:
                        if not same_model_identity(config, settings.config) or config.model_name != settings.config.model_name:
                            for message in runner.messages:
                                message.pop("provider_state", None)
                        config = settings.config
                        redaction.enter_context(redaction_secrets(*settings.secrets))
                        runner.model = settings.build_model()
                        runner.spec = AgentSpec.from_config(config)
                    continue
                if command.startswith("/") and command not in {"/skill", "/plan", "/tasks"}:
                    print("Unknown command; use /tasks, /plan, /settings or /reasoning.", file=sys.stderr)
                    continue
            else:
                prompt = prompts.pop(0)
            if prompt.strip().split(maxsplit=1)[0] == "/tasks":
                from app.agent.task_commands import TaskCommands
                turn = TaskCommands(runner, conversation, config=config,
                    backend=backend if backend is not None else UnavailableBackend(),
                    model_factory=settings.build_model,
                    recovery_budget=recovery_budget_for(config, conversation),
                    approve=lambda preview: local_approval(preview, command="chat", non_interactive=not interactive),
                    on_state=lambda state: on_event({"type": "task_batch_changed", "batch": state})).handle(prompt)
                turns += 1
                status = turn.status
                conversation.save(messages=runner.messages, turns=turns, status=status)
                emit(redact_value({"status": status, "answer": turn.answer, "error_code": turn.error_code,
                                   "turn": turns}), command="chat",
                     session_id=conversation.session_id, event_type="chat_turn")
                if not interactive:
                    break
                continue
            conversation.save(messages=runner.messages, turns=turns)
            gate = create_chat_gate(workspace, backend if backend is not None else UnavailableBackend(),
                                    actor="local-cli-user", run_id=str(uuid4()), store=store)
            try:
                conversation.restore_execution_evidence(gate)
                conversation.link_operation_session(gate.approvals.session_id)
                from app.tools.artifacts import ArtifactStore
                with ArtifactStore(workspace, gate.policy.context.run_id) as artifacts:
                    runner.tool_registry = ChatToolRegistry(gate, max_output_chars=config.max_output_chars, artifact_store=artifacts, enabled_tools=config.enabled_tools)
                    turn = runner.ask(prompt)
            finally:
                gate.close()
            turns += 1
            status = turn.status
            conversation.save(messages=runner.messages, turns=turns)
            emit(redact_value({"status": turn.status, "answer": turn.answer, "error_code": turn.error_code, "model_calls": turn.model_calls, "tool_calls": turn.tool_calls, "turn": turns, "operation_session_id": gate.approvals.session_id, "completion_report": turn.completion_report}), command="chat", session_id=conversation.session_id, event_type="chat_turn")
            if not interactive or status not in {"incomplete", "truncated", "completed"}:
                break
    except (EOFError, KeyboardInterrupt):
        status = "cancelled"
    code = APPROVAL_EXIT_CODE if status == "awaiting_approval" else 1 if turn is not None and turn.error_code in {"invalid_tasks", "tasks_not_completed"} else 0 if status == "completed" or (status in {"incomplete", "truncated"} and (turn is None or turn.completion_report is None)) else 1
    payload = {"status": status, "turns": turns}
    if turn is not None and turn.error_code:
        payload["error"] = {"code": turn.error_code}
    if turn is not None and turn.completion_report is not None:
        payload["completion_report"] = turn.completion_report
    emit(redact_value(payload), command="chat", session_id=conversation.session_id, cli_exit_code=code)
    return code


def configured_backend(settings=None):
    mode = settings.execution_mode if settings is not None else environment_value(os.environ, "CODEATLAS_EXECUTION_MODE")
    if mode == "local":
        executable = settings.powershell_executable if settings is not None else environment_value(os.environ, "CODEATLAS_POWERSHELL_EXECUTABLE")
        return LocalBackend(executable)
    if mode == "disabled":
        return UnavailableBackend()
    image = settings.sandbox_image_id if settings is not None else environment_value(os.environ, "CODEATLAS_SANDBOX_IMAGE_ID")
    if image is None:
        return UnavailableBackend()
    executable = settings.docker_executable if settings is not None else environment_value(os.environ, "CODEATLAS_DOCKER_EXECUTABLE")
    return DockerBackend(image, executable=executable)


def local_approval(preview, *, command="patch", non_interactive=False):
    emit(redact_value({"status": "preview", **preview}) if command == "chat" else {"status": "preview", **preview}, command=command, cli_exit_code=APPROVAL_EXIT_CODE, event_type="approval_preview")
    if non_interactive or not _stream_is_tty(sys.stdin) or not _stream_is_tty(sys.stdout) or not _stream_is_tty(sys.stderr):
        return None
    operation_id = preview["operation"]["operation_id"]
    print(f"To approve this operation type approve {operation_id}; any other input denies: ", file=sys.stderr, flush=True)
    return input("") == f"approve {operation_id}"


def persistence_error(gate=None):
    result: dict[str, object] = {"status": "error", "error": {"code": "persistence_error", "message": "State persistence failed; operation stopped."}}
    if gate is not None:
        result["status"] = "unknown"
        result["requires_reconciliation"] = True
        return finish_gate_command(gate, result, 2, status="unknown", command="persistence")
    emit(result, command="persistence", cli_exit_code=2)
    return 2


def print_gate_result(gate, result, *, command, event_type="operation_result"):
    session_id = gate.approvals.session_id if gate is not None and gate.store is not None else None
    emit(result, command=command, session_id=session_id, event_type=event_type)


def finish_gate_command(gate, result, exit_code, *, status=None, command="execution"):
    if gate is not None and gate.store is not None:
        try:
            gate.store.update_session(gate.approvals.session_id, status=status or result["status"], payload=result, checkpoint=gate.checkpoint())
        except (PersistenceError, OSError, ValueError):
            gate.freeze()
            return persistence_error()
    session_id = gate.approvals.session_id if gate is not None and gate.store is not None else None
    emit(result, command=command, cli_exit_code=exit_code, session_id=session_id, event_type="result")
    return exit_code


def patch_command(args, workspace, backend, store=None):
    context = AuthorizationContext(actor="local-cli-user", run_id=str(uuid4()), workspace=str(workspace), capabilities=frozenset({"apply_patch", "run_tests"}))
    gate = None
    try:
        gate = ExecutionGate(context, backend, store=store)
        registry = ControlledToolRegistry(gate)
        with Path(args.patch_file).open("rb") as stream:
            payload = stream.read(16001)
        if len(payload) > 16000:
            raise ValueError("CLI patch JSON exceeds 16000 bytes.")
        arguments = decode_arguments(payload.decode("utf-8"))
        proposal = gate.propose_patch(arguments)
        if proposal["status"] != "awaiting_approval":
            return finish_gate_command(gate, proposal, 2, command="patch")
        result = registry.resolve_approval(proposal["operation_id"], lambda preview: local_approval(preview, command="patch", non_interactive=args.non_interactive))
        if result.get("error", {}).get("code") == "persistence_error":
            return persistence_error(gate)
        if result["status"] == "awaiting_approval":
            return finish_gate_command(gate, result, APPROVAL_EXIT_CODE, command="patch")
        if result["status"] != "succeeded":
            return finish_gate_command(gate, result, 1, command="patch")
        print_gate_result(gate, result, command="patch")
        run_status = "incomplete"
        if args.verify_paths is not None:
            proposal = gate.propose_tests({"paths": args.verify_paths, "start_directory": args.test_start, "pattern": args.test_pattern})
            if proposal["status"] != "awaiting_approval":
                return finish_gate_command(gate, proposal, 2, command="run_tests")
            result = registry.resolve_approval(proposal["operation_id"], lambda preview: local_approval(preview, command="run_tests", non_interactive=args.non_interactive))
            if result.get("error", {}).get("code") == "persistence_error":
                return persistence_error(gate)
            if result["status"] == "awaiting_approval":
                return finish_gate_command(gate, result, APPROVAL_EXIT_CODE, command="run_tests")
            print_gate_result(gate, result, command="run_tests")
            if result["status"] != "succeeded":
                run_status = result["status"]
                if result["status"] == "unavailable":
                    run_status = "backend_unavailable"
                elif isinstance(result.get("error"), dict) and result["error"].get("code") in {"timeout", "output_limit", "operation_budget_exhausted", "output_budget_exhausted", "tool_budget_exhausted", "repair_budget_exhausted", "patch_budget_exhausted", "diff_budget_exhausted", "file_limit", "byte_limit", "scan_limit", "depth_limit", "manifest_limit"}:
                    run_status = "budget_exhausted"
        report = build_completion_report("Apply and verify a controlled patch", gate, run_status=run_status)
        return finish_gate_command(gate, report, 0 if report["is_complete"] else 1, command="patch")
    except PersistenceError:
        return persistence_error()
    except (ApprovalConflict, ValueError, OSError) as error:
        code = getattr(error, "code", "patch_rejected")
        exit_code = 1 if code in {"cancelled", "timeout", "previously_denied", "approval_denied", "workspace_changed"} else 2
        status = "cancelled" if code == "cancelled" else "denied"
        return finish_gate_command(gate, {"status": status, "error": {"code": code, "message": str(error)}}, exit_code, command="patch")
    except (EOFError, KeyboardInterrupt):
        return finish_gate_command(gate, {"status": "cancelled", "error": {"code": "cancelled"}}, 1)
    finally:
        if gate is not None:
            gate.close()


def run_tests_command(args, workspace, backend, store=None):
    context = AuthorizationContext(actor="local-cli-user", run_id=str(uuid4()), workspace=str(workspace))
    gate = None
    try:
        gate = ExecutionGate(context, backend, store=store)
        proposal = gate.propose_tests({"paths": args.run_tests, "start_directory": args.test_start, "pattern": args.test_pattern})
        if proposal["status"] != "awaiting_approval":
            return finish_gate_command(gate, proposal, 2, command="run_tests")
        operation_id = proposal["operation_id"]

        def display(preview):
            emit({"status": "preview", **preview}, command="run_tests", cli_exit_code=APPROVAL_EXIT_CODE, event_type="approval_preview")

        gate.preview(operation_id, emit=display)
        if args.non_interactive or not _stream_is_tty(sys.stdin) or not _stream_is_tty(sys.stdout) or not _stream_is_tty(sys.stderr):
            return finish_gate_command(gate, {"status": "awaiting_approval", "operation_id": operation_id, "error": {"code": "interactive_confirmation_required"}}, APPROVAL_EXIT_CODE, command="run_tests")
        print(f"To run these isolated tests type approve {operation_id}; any other input denies: ", file=sys.stderr, flush=True)
        answer = input("")
        if answer != f"approve {operation_id}":
            gate.deny(operation_id)
            return finish_gate_command(gate, {"status": "denied", "operation_id": operation_id}, 1, command="run_tests")
        gate.confirm(operation_id)
        result = gate.execute(operation_id)
        if result.get("error", {}).get("code") == "persistence_error":
            return persistence_error(gate)
        return finish_gate_command(gate, result, 0 if result["status"] == "succeeded" else 1, command="run_tests")
    except PersistenceError:
        return persistence_error()
    except (ApprovalConflict, AuthorizationError, SnapshotError, ValueError, OSError) as error:
        code = getattr(error, "code", "execution_rejected")
        exit_code = 1 if code in {"cancelled", "timeout", "previously_denied", "approval_denied", "workspace_changed", "isolation_unavailable", "docker_unavailable"} else 2
        status = "cancelled" if code == "cancelled" else "denied"
        return finish_gate_command(gate, {"status": status, "error": {"code": code, "message": str(error)}}, exit_code, command="run_tests")
    except (EOFError, KeyboardInterrupt):
        return finish_gate_command(gate, {"status": "cancelled", "error": {"code": "cancelled"}}, 1)
    finally:
        if gate is not None:
            gate.close()


def cleanup_container_command(args, backend, store):
    if store is None:
        emit({"status": "error", "error": {"code": "state_dir_required", "message": "Container cleanup requires original --persist, --state-dir or configured state directory."}}, command="cleanup_container", cli_exit_code=2)
        return 2
    session_id, operation_id = args.cleanup_container
    manager = RecoveryManager(store)
    try:
        if not args.confirm_cleanup or args.non_interactive:
            result = manager.preview_cleanup(session_id, operation_id, backend)
            code = APPROVAL_EXIT_CODE if result.get("requires_confirmation") is True else result_exit_code(result, "cleanup_container")
        else:
            result = manager.cleanup_orphan(session_id, operation_id, backend, args.confirm_cleanup)
            code = 0 if result.get("status") == "abandoned" and result.get("cleanup_confirmed") is True and result.get("requires_reconciliation") is False else result_exit_code(result, "cleanup_container")
        emit({**result, "session_id": session_id, "operation_id": operation_id}, command="cleanup_container", cli_exit_code=code)
        return code
    except (PersistenceError, ValueError, OSError) as error:
        emit({"status": "error", "error": {"code": getattr(error, "code", "recovery_failed"), "message": str(error)}, "replayed": False}, command="cleanup_container", cli_exit_code=2)
        return 2


def recovery_command(args, store):
    if store is None:
        command = "inspect" if args.inspect_session is not None else "resume" if args.resume_session is not None else "reconcile"
        emit({"status": "error", "error": {"code": "state_dir_required", "message": "Resume requires --persist, --state-dir or configured state directory."}}, command=command, cli_exit_code=2)
        return 2


    manager = RecoveryManager(store)
    try:
        if args.inspect_session is not None:
            result = manager.inspect(args.inspect_session)
            if "conversation" in result["session"]:
                result["operation_sessions"] = [manager.inspect(session_id) for session_id in ChatConversation.linked_operation_sessions(result)]
            code = 0
        elif args.resume_session is not None:
            records = store.read_session(args.resume_session)
            if "conversation" in records["session"]:
                conversation = ChatConversation(store=store, workspace=store.workspace, session_id=args.resume_session)
                result = {"status": "ok", "session_id": conversation.session_id, "workspace_check": "unchanged", "replayed": False, "turns": conversation.turns}
            else:
                result = manager.resume(args.resume_session)
            code = result_exit_code(result, "resume")
        else:
            session_id, operation_id = args.reconcile
            result = manager.reconcile(session_id, operation_id)
            if result.get("requires_reconciliation") or result.get("status") == "unknown":
                reconciliation_outcome = "unknown"
            elif result.get("workspace_check") == "changed":
                reconciliation_outcome = "conflict"
            elif result.get("workspace_check") == "unavailable":
                reconciliation_outcome = "incomplete"
            else:
                reconciliation_outcome = "completed"
            code = 0 if reconciliation_outcome == "completed" else 1
        command = "inspect" if args.inspect_session is not None else "resume" if args.resume_session is not None else "reconcile"
        if args.reconcile is not None and result.get("requires_reconciliation"):
            result = {**result, "cleanup_preview_arguments": ["--cleanup-container", *args.reconcile]}
        emit(result, command=command, cli_exit_code=code, outcome=reconciliation_outcome if args.reconcile is not None else None)
        return code
    except ConversationError as error:
        status = "conflict" if error.code == "workspace_changed" else "incomplete" if error.code == "snapshot_unavailable" else "unknown" if error.code == "operation_outcome_unknown" else "error"
        code = 1 if status in {"conflict", "incomplete", "unknown"} else 2
        emit({"status": status, "error": {"code": error.code, "message": str(error)}, "replayed": False}, command="resume", cli_exit_code=code)
        return code
    except (PersistenceError, ValueError, OSError) as error:
        command = "inspect" if args.inspect_session is not None else "resume" if args.resume_session is not None else "reconcile"
        emit({"status": "error", "error": {"code": getattr(error, "code", "recovery_failed"), "message": str(error)}}, command=command, cli_exit_code=2)
        return 2


def logs_command(args, store):
    """Read bounded, already-redacted audit events without resuming work."""
    if store is None:
        emit({"status": "error", "error": {"code": "state_dir_required", "message": "Logs require --persist, --state-dir or configured state directory."}}, command="logs", cli_exit_code=2)
        return 2
    try:
        if type(args.log_limit) is not int or not 1 <= args.log_limit <= 1000:
            raise ValueError("Log limit must be between 1 and 1000.")
        result = store.read_events(args.logs_session, limit=args.log_limit, event_type=args.log_type)
        emit({"status": "ok", "session_id": args.logs_session, **result}, command="logs", cli_exit_code=0)
        return 0
    except (PersistenceError, ValueError, OSError) as error:
        emit({"status": "error", "error": {"code": "logs_unavailable", "message": str(error)}}, command="logs", cli_exit_code=2)
        return 2


def command_name(args):
    if getattr(args, "memory", None) is not None:
        return "memory"
    if getattr(args, "inspect_session", None) is not None:
        return "inspect"
    if getattr(args, "logs_session", None) is not None:
        return "logs"
    if getattr(args, "resume_session", None) is not None:
        return "resume"
    if getattr(args, "reconcile", None) is not None:
        return "reconcile"
    if getattr(args, "cleanup_container", None) is not None:
        return "cleanup_container"
    names = (("list_path", "list_files"), ("read_path", "read_file"), ("search_query", "search_text"), ("rules_path", "rules"), ("patch_file", "patch"))
    for attribute, name in names:
        if getattr(args, attribute) is not None:
            return name
    for name in ("check", "chat", "sessions", "git_status", "git_diff", "backend_check", "run_tests"):
        if getattr(args, name):
            return name
    return "check"


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    streams_are_tty = _stream_is_tty(sys.stdout) and _stream_is_tty(sys.stderr)
    with invocation(ProgressRenderer(is_tty=streams_are_tty)) as output:
        try:
            code = _main(argv, output)
        except (EOFError, KeyboardInterrupt):
            emit({"status": "cancelled", "error": {"code": "cancelled"}}, command=output.command)
            code = 1
        except Exception:
            emit({"status": "error", "error": {"code": "cli_error", "message": "CLI failed; inspect session evidence."}}, command=output.command)
            code = 1
        output.finish(code)
        return code


def _main(argv, output):
    parser = build_parser(contract_errors=True)
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if "--non-interactive" in raw_argv:
        output.renderer.is_tty = False
    try:
        args = parser.parse_args(raw_argv)
    except CliArgumentError:
        emit({"status": "error", "error": {"code": "invalid_arguments", "message": "Invalid command-line arguments."}}, command="parse", cli_exit_code=2)
        return 2
    except SystemExit as error:
        if error.code == 0:
            raise
        emit({"status": "error", "error": {"code": "invalid_arguments", "message": "Invalid command-line arguments."}}, command="parse", cli_exit_code=2)
        return 2
    if args.non_interactive:
        output.renderer.is_tty = False
    selected_command = command_name(args)
    terminal = all(_stream_is_tty(stream) for stream in (sys.stdin, sys.stdout, sys.stderr))
    args.use_tui = args.tui or (selected_command == "check" and not args.check and not args.non_interactive and terminal)
    if args.configure_model and (not terminal or args.non_interactive):
        emit({"status": "error", "error": {"code": "settings_requires_tty", "message": "Model configuration requires an interactive terminal; pipes and JSONL never prompt for or save keys."}}, command="chat", cli_exit_code=2)
        return 2
    if args.use_tui:
        output.command = "chat"
        output.renderer.is_tty = False
        if not terminal or args.non_interactive:
            emit({"status": "error", "error": {"code": "tui_requires_tty", "message": "TUI requires stdin, stdout and stderr terminals; use --chat --prompt for pipes."}}, command="chat", cli_exit_code=2)
            return 2
        output.tui = True
    else:
        output.command = selected_command
    invalid_modifier = (args.configure_model and not (args.chat or args.use_tui or args.resume_session is not None)) or (args.verify_paths is not None and args.patch_file is None) or (args.path is not None and args.search_query is None and args.path != ".") or ((args.test_start is not None or args.test_pattern is not None) and args.run_tests is None and args.verify_paths is None) or ((args.log_type is not None or args.log_limit != 100) and args.logs_session is None) or (args.chat_prompt is not None and not args.chat and args.resume_session is None) or (args.confirm_cleanup is not None and args.cleanup_container is None)
    if invalid_modifier:
        emit({"status": "error", "error": {"code": "invalid_arguments", "message": "Extra arguments do not apply to this operation."}}, command=output.command, cli_exit_code=2)
        return 2
    args.path = "." if args.path is None else args.path
    args.test_start = "tests" if args.test_start is None else args.test_start
    args.test_pattern = "test*.py" if args.test_pattern is None else args.test_pattern
    try:
        output.set_human_context(**{
            label: str(Path(value).expanduser().resolve())
            for label, value in (("workspace", args.workspace), ("config", args.config), ("state_dir", args.state_dir))
            if value is not None
        })
        overrides = {name: getattr(args, name) for name in ("workspace", "state_dir", "persist", "model_endpoint", "model_protocol", "model_name", "model_reasoning_effort", "model_timeout_seconds", "max_model_turns", "max_tool_calls", "max_output_chars", "sandbox_image_id", "docker_executable", "execution_mode", "powershell_executable", "recovery_budget_file")}
        settings = load_cli_settings(overrides, config_path=args.config, default_persist=args.use_tui)
        workspace = settings.workspace
        config = settings.config
        args.state_dir = settings.state_dir
        args.settings = settings
        args.model_config_path = settings.config_file or Path(args.config or environment_value(os.environ, "CODEATLAS_CONFIG") or default_config_path()).expanduser().absolute()
        output.set_human_context(
            workspace=str(workspace),
            config=str(settings.config_file or default_config_path()),
            state_dir=str(args.state_dir) if args.state_dir is not None else str(settings.default_state_dir),
            default_state_directory=str(settings.default_state_dir),
            persistence_enabled=settings.persistence_enabled,
        )
        backend = configured_backend(settings)
        if hasattr(backend, "validate_workspace"):
            backend.validate_workspace(workspace)
    except (OSError, ValueError) as error:
        emit({"status": "invalid_configuration", "error": {"code": "invalid_configuration", "message": str(error)}}, command="configuration", cli_exit_code=2)
        return 2
    store = None
    lease = None
    persistence_failed = False
    try:
        selected_command = command_name(args)
        observer = selected_command in {"check", "inspect", "logs", "sessions"} and not args.use_tui
        if args.state_dir is not None:
            validate_state_directory(args.state_dir, workspace=workspace)
        if not observer and (settings.persistence_enabled or args.use_tui or selected_command in {"chat", "patch", "run_tests", "resume", "reconcile", "backend_check", "cleanup_container"}):
            lease = WorkspaceWriteLease(workspace).acquire()
        if settings.persistence_enabled and (args.use_tui or selected_command not in {"check", "backend_check"}):
            store = SQLiteStore(args.state_dir, workspace=workspace, read_only=observer)
        code = run_command(args, workspace, config, backend, store=store)
    except (WorkspaceBusyError, WorkspaceRecoveryError) as error:
        emit({"status": "conflict", "error": {"code": error.code, "message": str(error)}}, command=command_name(args), cli_exit_code=2)
        return 2
    except PersistenceError:
        persistence_failed = True
    finally:
        if store is not None:
            try:
                store.close()
            except PersistenceError:
                persistence_failed = True
        if lease is not None:
            lease.release()
    if persistence_failed:
        if args.use_tui and output.pending is not None:
            payload = dict(output.pending[0])
            if payload.get("status") not in {"unknown", "conflict"}:
                payload["status"] = "error"
            payload["error"] = {"code": "persistence_error", "message": "Session save or close failed; inspect recorded operation outcomes."}
            emit(payload, command="chat", cli_exit_code=2)
            return 2
        return persistence_error()
    return code


def run_command(args, workspace, config, backend, *, store=None):
    if args.memory is not None:
        result = memory_command(workspace, args.memory)
        if result is None:
            raise ValueError("Unknown memory command.")
        emit({"status": "ok", "answer": result}, command="memory", cli_exit_code=0)
        return 0
    if getattr(args, "use_tui", False):
        from app.tui.application import run_tui
        model_settings = ModelSettingsSession(config, args.model_config_path, sources=args.settings.sources)
        payload, code = run_tui(workspace, model_settings.config, backend, store=store, model_factory=model_settings.build_model, model_settings=model_settings, configure_model=args.configure_model)
        emit(redact_value(payload), command="chat", cli_exit_code=code)
        return code
    if args.sessions:
        if store is None:
            emit({"status": "error", "error": {"code": "state_dir_required", "message": "Session list requires --persist or --state-dir."}}, command="sessions", cli_exit_code=2)
            return 2
        emit({"status": "ok", "sessions": store.list_sessions()}, command="sessions", cli_exit_code=0)
        return 0
    if getattr(args, "cleanup_container", None) is not None:
        return cleanup_container_command(args, backend, store)
    if args.resume_session is not None and (args.chat_prompt is not None or (not args.non_interactive and all(_stream_is_tty(stream) for stream in (sys.stdin, sys.stdout, sys.stderr)))):
        if store is None:
            return recovery_command(args, store)
        records = store.read_session(args.resume_session)
        if "conversation" in records["session"]:
            return chat_command(args, workspace, config, backend=backend, store=store, session_id=args.resume_session)
        if args.chat_prompt is not None:
            emit({"status": "error", "error": {"code": "invalid_arguments", "message": "Only chat sessions support --resume with --prompt."}}, command="resume", cli_exit_code=2)
            return 2
    if args.logs_session is not None:
        return logs_command(args, store)
    if args.inspect_session is not None or args.resume_session is not None or args.reconcile is not None:
        return recovery_command(args, store)
    if args.backend_check:
        result = WorkspaceRecoveryRegistry(workspace).check_backend(backend)
        emit(result, command="backend_check", cli_exit_code=0 if result["status"] == "ready" else 1)
        return 0 if result["status"] == "ready" else 1
    if args.run_tests is not None:
        return run_tests_command(args, workspace, backend, store=store)
    if args.patch_file is not None:
        return patch_command(args, workspace, backend, store=store)
    if args.chat:
        return chat_command(args, workspace, config, backend=backend, store=store)
    command = None
    arguments = {}
    if args.list_path is not None:
        command, arguments = "list_files", {"path": args.list_path}
    elif args.read_path is not None:
        command, arguments = "read_file", {"path": args.read_path}
    elif args.search_query is not None:
        command, arguments = "search_text", {"query": args.search_query, "path": args.path}
    elif args.git_status:
        command, arguments = "git_status", {}
    elif args.git_diff:
        command, arguments = "git_diff", {}
    elif args.rules_path is not None:
        command, arguments = "rules", {"target": args.rules_path}
    if command is not None:
        session = SessionRecord(workspace=str(workspace), task=f"cli:{command}", store=store)
        registry = ReadOnlyToolRegistry(workspace, max_output_chars=config.max_output_chars, cancelled=lambda: False)
        registry.attach_recorder(session)
        result = registry.execute(command, arguments)
        session.finish(result.get("status", "error"), payload=result)
        result["session_id"] = session.session_id
        command_exit = result_exit_code(result, command)
        emit(result, command=command, cli_exit_code=command_exit)
        return command_exit
    from app.core.version import build_info

    emit({"build": build_info(), "status": "ok", "workspace": str(workspace), "model_configured": bool(config.model_endpoint), "tools_enabled": True, "execution_enabled": False, "execution_backend": backend.identity(), "execution_requires": "backend_check_and_explicit_local_approval", "patch_requires": "base_hash_and_explicit_local_approval", "persistence_enabled": args.settings.persistence_enabled, "state_backend": "sqlite", "state_database": str(Path(args.state_dir) / "state.sqlite3") if args.state_dir is not None else None, "default_state_directory": str(args.settings.default_state_dir), "configuration_file": str(args.settings.config_file) if args.settings.config_file is not None else None, "configuration_sources": args.settings.sources, "configuration_precedence": ["command_line", "environment", "config_file", "default"], "recovery_supported": True, "recovery_replays_side_effects": False, "supported_commands": list(COMMANDS), "exit_codes": EXIT_CODES, "jsonl": True, "non_interactive": {"approval": "preview_only", "implicit_approval": False}, "non_interactive_approval": "never"}, command="check", cli_exit_code=0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
