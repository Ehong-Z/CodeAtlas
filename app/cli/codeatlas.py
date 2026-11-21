import argparse
import os
from pathlib import Path
import sys
from uuid import uuid4

from app.core.config import MODEL_PROTOCOLS, MODEL_REASONING_EFFORTS, environment_value, load_cli_settings
from app.core.paths import default_config_path
from app.execution.backend import UnavailableBackend
from app.execution.docker import DockerBackend
from app.execution.gate import ExecutionGate
from app.execution.snapshot import SnapshotError
from app.harness.persistence import PersistenceError, SQLiteStore
from app.harness.recovery import RecoveryManager
from app.harness.runner import run_task
from app.harness.session import SessionRecord
from app.harness.spec import AgentSpec
from app.harness.completion import build_completion_report
from app.runtime.messages import decode_arguments
from app.runtime.model import FakeModel
from app.runtime.chat import ChatRunner
from app.runtime.conversation import ChatConversation, ConversationError
from app.runtime.redaction import redact_value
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
    parser_type = ContractArgumentParser if contract_errors else argparse.ArgumentParser
    parser = parser_type(prog="codeatlas", description="CodeAtlas 本地编码 Agent", allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="检查本地运行环境和执行配置")
    mode.add_argument("--demo", action="store_true", help="运行不调用网络的假模型演示")
    mode.add_argument("--chat", action="store_true", help="启动持续对话；写入和隔离测试必须逐项审批")
    mode.add_argument("--tui", action="store_true", help="启动全屏终端界面；需要三路终端")
    mode.add_argument("--list", dest="list_path", metavar="PATH", help="列出工作区文件")
    mode.add_argument("--read", dest="read_path", metavar="PATH", help="读取 UTF-8 文本文件")
    mode.add_argument("--search", dest="search_query", metavar="TEXT", help="搜索工作区文本")
    mode.add_argument("--git-status", action="store_true", help="观察工作区 Git 状态")
    mode.add_argument("--git-diff", action="store_true", help="观察受限的暂存区与工作树 Diff")
    mode.add_argument("--rules", dest="rules_path", metavar="PATH", help="加载作用域内 AGENTS.md")
    mode.add_argument("--backend-check", action="store_true", help="检查强制隔离后端，不执行仓库代码")
    mode.add_argument("--run-tests", nargs="+", metavar="PATH", help="预览所选路径的隔离测试；执行需要本地交互确认")
    mode.add_argument("--patch", dest="patch_file", metavar="JSON_FILE", help="读取结构化补丁文件，预览并交互审批后修改已有文件")
    mode.add_argument("--inspect", dest="inspect_session", metavar="SESSION_ID", help="只读检查持久化会话证据")
    mode.add_argument("--sessions", action="store_true", help="列出当前工作区的持久化会话")
    mode.add_argument("--resume", dest="resume_session", metavar="SESSION_ID", help="恢复并核对持久化会话，不重放副作用")
    mode.add_argument("--reconcile", nargs=2, metavar=("SESSION_ID", "OPERATION_ID"), help="核对未知操作，不重放副作用")
    parser.add_argument("--verify-paths", nargs="+", metavar="PATH", help="补丁应用后另行审批并隔离测试所选路径")
    parser.add_argument("--workspace", help="目标工作区目录，默认当前目录")
    parser.add_argument("--config", metavar="TOML_FILE", help="用户 TOML 配置文件")
    parser.add_argument("--state-dir", metavar="PATH", help="工作区外的可选 SQLite 状态目录")
    parser.add_argument("--persist", action=argparse.BooleanOptionalAction, default=None, help="使用按工作区隔离的默认状态目录；--no-persist 使用内存")
    parser.add_argument("--model-endpoint", help="模型端点配置，不自动启用真实请求")
    parser.add_argument("--model-protocol", choices=sorted(MODEL_PROTOCOLS), help="模型 API 协议，默认 openai_chat")
    parser.add_argument("--model-name", help="模型名称")
    parser.add_argument("--model-reasoning-effort", choices=sorted(MODEL_REASONING_EFFORTS), help="可选模型推理强度，省略时使用服务端默认值")
    parser.add_argument("--model-timeout-seconds", type=float, help="模型请求超时预算")
    parser.add_argument("--max-model-turns", type=int, help="模型轮数预算")
    parser.add_argument("--max-tool-calls", type=int, help="工具调用预算")
    parser.add_argument("--max-output-chars", type=int, help="输出字符预算")
    parser.add_argument("--sandbox-image-id", help="可信本地 Docker 镜像完整 ID")
    parser.add_argument("--docker-executable", help="工作区外的可信 Docker 启动器绝对路径")
    parser.add_argument("--non-interactive", action="store_true", help="强制只预览，不提示或批准副作用")
    parser.add_argument("--path", help="搜索命令的相对目标路径，默认 .")
    parser.add_argument("--test-start", help="快照内的测试发现目录，默认 tests")
    parser.add_argument("--test-pattern", help="测试文件名模式，默认 test*.py")
    parser.add_argument("--prompt", dest="chat_prompt", help="非交互聊天模式使用的一次性提示")
    return parser


def build_chat_model(config):
    """Create the configured model adapter without enabling implicit network use."""
    if not config.model_endpoint:
        raise ValueError("CODEATLAS_MODEL_ENDPOINT")
    from app.runtime import model as runtime_model

    if config.model_protocol == "openai_chat":
        adapter = getattr(runtime_model, "OpenAICompatibleModel", None)
    else:
        from app.runtime.model_factory import model_adapter_type
        adapter = model_adapter_type(config.model_protocol)
    if adapter is None:
        raise ValueError("模型适配器尚未安装。")
    return adapter(config.model_endpoint, config.model_name, timeout_seconds=config.model_timeout_seconds, reasoning_effort=config.model_reasoning_effort)


def chat_command(args, workspace, config, *, backend=None, store=None, session_id=None):
    try:
        model = build_chat_model(config)
    except (ValueError, OSError) as error:
        emit({"status": "error", "error": {"code": "model_not_configured", "message": str(error)}}, command="chat", cli_exit_code=2)
        return 2
    interactive = all(_stream_is_tty(stream) for stream in (sys.stdin, sys.stdout, sys.stderr)) and not args.non_interactive
    prompts = []
    if not interactive:
        prompt = args.chat_prompt
        if prompt is None:
            prompt = sys.stdin.read()
        if isinstance(prompt, str) and prompt.strip():
            prompts = [prompt.strip()]
        else:
            emit({"status": "error", "error": {"code": "invalid_arguments", "message": "非交互聊天需要 --prompt 或标准输入。"}}, command="chat", cli_exit_code=2)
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
        spec=AgentSpec(max_model_turns=config.max_model_turns, max_tool_calls=config.max_tool_calls, max_output_chars=config.max_output_chars),
        on_event=on_event,
        approval_handler=lambda preview: local_approval(preview, command="chat", non_interactive=not interactive),
    )
    runner.restore_history(conversation.messages)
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
            else:
                prompt = prompts.pop(0)
            conversation.save(messages=runner.messages, turns=turns)
            context = AuthorizationContext(actor="local-cli-user", run_id=str(uuid4()), workspace=str(workspace), capabilities=frozenset({"apply_patch", "run_tests"}))
            gate = ExecutionGate(context, backend if backend is not None else UnavailableBackend(), store=store)
            try:
                conversation.link_operation_session(gate.approvals.session_id)
                runner.tool_registry = ChatToolRegistry(gate, max_output_chars=config.max_output_chars)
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
    code = APPROVAL_EXIT_CODE if status == "awaiting_approval" else 0 if status == "completed" or (status in {"incomplete", "truncated"} and (turn is None or turn.completion_report is None)) else 1
    payload = {"status": status, "turns": turns}
    if turn is not None and turn.error_code:
        payload["error"] = {"code": turn.error_code}
    if turn is not None and turn.completion_report is not None:
        payload["completion_report"] = turn.completion_report
    emit(redact_value(payload), command="chat", session_id=conversation.session_id, cli_exit_code=code)
    return code


def configured_backend(settings=None):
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
    print(f"批准以上操作请输入 approve {operation_id}；其他输入拒绝：", file=sys.stderr, flush=True)
    return input("") == f"approve {operation_id}"


def persistence_error(gate=None):
    result: dict[str, object] = {"status": "error", "error": {"code": "persistence_error", "message": "持久化状态失败，操作已停止。"}}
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
            raise ValueError("CLI补丁JSON超过16000字节。")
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
        report = build_completion_report("应用并验证受控补丁", gate, run_status=run_status)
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
        print(f"执行以上隔离测试请输入 approve {operation_id}；其他输入拒绝：", file=sys.stderr, flush=True)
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


def recovery_command(args, store):
    if store is None:
        command = "inspect" if args.inspect_session is not None else "resume" if args.resume_session is not None else "reconcile"
        emit({"status": "error", "error": {"code": "state_dir_required", "message": "恢复命令需要 --persist、--state-dir 或配置的状态目录。"}}, command=command, cli_exit_code=2)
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


def command_name(args):
    if getattr(args, "inspect_session", None) is not None:
        return "inspect"
    if getattr(args, "resume_session", None) is not None:
        return "resume"
    if getattr(args, "reconcile", None) is not None:
        return "reconcile"
    names = (("list_path", "list_files"), ("read_path", "read_file"), ("search_query", "search_text"), ("rules_path", "rules"), ("patch_file", "patch"))
    for attribute, name in names:
        if getattr(args, attribute) is not None:
            return name
    for name in ("check", "demo", "chat", "sessions", "git_status", "git_diff", "backend_check", "run_tests"):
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
            emit({"status": "error", "error": {"code": "cli_error", "message": "CLI 失败，请核对会话证据。"}}, command=output.command)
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
        emit({"status": "error", "error": {"code": "invalid_arguments", "message": "命令行参数无效。"}}, command="parse", cli_exit_code=2)
        return 2
    except SystemExit as error:
        if error.code == 0:
            raise
        emit({"status": "error", "error": {"code": "invalid_arguments", "message": "命令行参数无效。"}}, command="parse", cli_exit_code=2)
        return 2
    if args.non_interactive:
        output.renderer.is_tty = False
    selected_command = command_name(args)
    terminal = all(_stream_is_tty(stream) for stream in (sys.stdin, sys.stdout, sys.stderr))
    args.use_tui = args.tui or (selected_command == "check" and not args.check and not args.non_interactive and terminal)
    if args.use_tui:
        output.command = "chat"
        output.renderer.is_tty = False
        if not terminal or args.non_interactive:
            emit({"status": "error", "error": {"code": "tui_requires_tty", "message": "TUI 需要 stdin、stdout 和 stderr 均连接终端；管道请使用 --chat --prompt。"}}, command="chat", cli_exit_code=2)
            return 2
    else:
        output.command = selected_command
    invalid_modifier = (args.verify_paths is not None and args.patch_file is None) or (args.path is not None and args.search_query is None and args.path != ".") or ((args.test_start is not None or args.test_pattern is not None) and args.run_tests is None and args.verify_paths is None) or (args.chat_prompt is not None and not args.chat and args.resume_session is None)
    if invalid_modifier:
        emit({"status": "error", "error": {"code": "invalid_arguments", "message": "命令附加参数不适用于当前操作。"}}, command=output.command, cli_exit_code=2)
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
        overrides = {name: getattr(args, name) for name in ("workspace", "state_dir", "persist", "model_endpoint", "model_protocol", "model_name", "model_reasoning_effort", "model_timeout_seconds", "max_model_turns", "max_tool_calls", "max_output_chars", "sandbox_image_id", "docker_executable")}
        settings = load_cli_settings(overrides, config_path=args.config, default_persist=args.use_tui)
        workspace = settings.workspace
        config = settings.config
        args.state_dir = settings.state_dir
        args.settings = settings
        output.set_human_context(
            workspace=str(workspace),
            config=str(settings.config_file or default_config_path()),
            state_dir=str(args.state_dir) if args.state_dir is not None else str(settings.default_state_dir),
            default_state_directory=str(settings.default_state_dir),
            persistence_enabled=args.state_dir is not None,
        )
        backend = configured_backend(settings)
        if hasattr(backend, "validate_workspace"):
            backend.validate_workspace(workspace)
    except (OSError, ValueError) as error:
        emit({"status": "invalid_configuration", "error": {"code": "invalid_configuration", "message": str(error)}}, command="configuration", cli_exit_code=2)
        return 2
    store = None
    persistence_failed = False
    try:
        if args.state_dir is not None:
            store = SQLiteStore(args.state_dir, workspace=workspace)
        code = run_command(args, workspace, config, backend, store=store)
    except PersistenceError:
        persistence_failed = True
    finally:
        if store is not None:
            try:
                store.close()
            except PersistenceError:
                persistence_failed = True
    if persistence_failed:
        if args.use_tui and output.pending is not None:
            payload = dict(output.pending[0])
            if payload.get("status") not in {"unknown", "conflict"}:
                payload["status"] = "error"
            payload["error"] = {"code": "persistence_error", "message": "会话保存或关闭失败，请核对已记录的操作结果。"}
            emit(payload, command="chat", cli_exit_code=2)
            return 2
        return persistence_error()
    return code


def run_command(args, workspace, config, backend, *, store=None):
    if getattr(args, "use_tui", False):
        from app.tui.application import run_tui
        payload, code = run_tui(workspace, config, backend, store=store, model_factory=lambda: build_chat_model(config))
        emit(redact_value(payload), command="chat", cli_exit_code=code)
        return code
    if args.sessions:
        if store is None:
            emit({"status": "error", "error": {"code": "state_dir_required", "message": "会话列表需要 --persist 或 --state-dir。"}}, command="sessions", cli_exit_code=2)
            return 2
        emit({"status": "ok", "sessions": store.list_sessions()}, command="sessions", cli_exit_code=0)
        return 0
    if args.resume_session is not None and (args.chat_prompt is not None or (not args.non_interactive and all(_stream_is_tty(stream) for stream in (sys.stdin, sys.stdout, sys.stderr)))):
        if store is None:
            return recovery_command(args, store)
        records = store.read_session(args.resume_session)
        if "conversation" in records["session"]:
            return chat_command(args, workspace, config, backend=backend, store=store, session_id=args.resume_session)
        if args.chat_prompt is not None:
            emit({"status": "error", "error": {"code": "invalid_arguments", "message": "只有聊天会话支持 --resume 与 --prompt。"}}, command="resume", cli_exit_code=2)
            return 2
    if args.inspect_session is not None or args.resume_session is not None or args.reconcile is not None:
        return recovery_command(args, store)
    if args.backend_check:
        result = backend.check()
        emit(result, command="backend_check", cli_exit_code=0 if result["status"] == "ready" else 1)
        return 0 if result["status"] == "ready" else 1
    if args.run_tests is not None:
        return run_tests_command(args, workspace, backend, store=store)
    if args.patch_file is not None:
        return patch_command(args, workspace, backend, store=store)
    if args.demo:
        result = run_task("演示阶段0协议", model=FakeModel([{"choices": [{"message": {"role": "assistant", "content": "已结束；尚未完成真实编码任务。"}, "finish_reason": "stop"}]}]), store=store, workspace=workspace)
        if result.error_code == "persistence_error":
            return persistence_error()
        payload = {"workspace": str(workspace), "status": result.status, "is_complete": result.is_complete, "model_calls": result.model_calls}
        if result.session_id is not None:
            payload["session_id"] = result.session_id
        emit(payload, command="demo", cli_exit_code=1)
        return 1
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
    emit({"status": "ok", "stage": "5C", "previous_stage": "5B", "cli_contract_stage": "5A", "workspace": str(workspace), "model_configured": bool(config.model_endpoint), "tools_enabled": True, "execution_enabled": False, "execution_backend": backend.identity(), "execution_requires": "backend_check_and_explicit_local_approval", "patch_requires": "base_hash_and_explicit_local_approval", "persistence_enabled": store is not None, "state_database": str(store.db_path) if store is not None else None, "default_state_directory": str(args.settings.default_state_dir), "configuration_file": str(args.settings.config_file) if args.settings.config_file is not None else None, "configuration_sources": args.settings.sources, "configuration_precedence": ["command_line", "environment", "config_file", "default"], "recovery_supported": True, "recovery_replays_side_effects": False, "supported_commands": list(COMMANDS), "exit_codes": EXIT_CODES, "jsonl": True, "non_interactive": {"approval": "preview_only", "implicit_approval": False}, "non_interactive_approval": "never"}, command="check", cli_exit_code=0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
