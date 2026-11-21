# 阶段5A：冻结 CLI 契约

日期：2026-11-17。

阶段5A冻结 `python -m app.cli.codeatlas` 的命令、JSONL 输出、终态、退出码和非交互审批边界。输出保留各命令已有业务字段，同时增加统一封套字段，方便脚本消费而不需要解析人类提示。

## 命令集合

| 命令 | `command` | 作用 |
| --- | --- | --- |
| `--check` | `check` | 检查能力、配置和状态目录 |
| `--demo` | `demo` | 运行无网络假模型演示 |
| `--list` / `--read` / `--search` | `list_files` / `read_file` / `search_text` | 受限只读工作树观察 |
| `--git-status` / `--git-diff` / `--rules` | 对应工具名 | Git 和规则观察 |
| `--backend-check` | `backend_check` | 检查强制隔离后端，不执行仓库代码 |
| `--run-tests` | `run_tests` | 预览并审批隔离测试 |
| `--patch` | `patch` | 预览并审批受控补丁，可选验证测试 |
| `--inspect` | `inspect` | 只读查看持久化证据，不重放副作用 |
| `--resume` | `resume` | 重启后核对并封存遗留操作，不重放副作用 |
| `--reconcile` | `reconcile` | 核对指定操作，不重放副作用 |

## JSONL 封套

每一行都是一个 JSON 对象，固定包含：`schema_version`、`contract`、`command`、`status`、`outcome`、`event_type`、`event`、`event_id`、`invocation_id`、`sequence`、`timestamp`、`terminal` 和 `cli_exit_code`。命令原有字段（例如 `operation_id`、`diff`、`error`、`session_id`）继续保留。

同一次进程调用共享 `invocation_id`，`sequence` 从0递增。预览行使用 `event_type=approval_preview`、`terminal=false`、`cli_exit_code=null`；操作中间结果使用 `operation_result`；最后一行使用 `event_type=result`、`terminal=true`，其 `cli_exit_code` 与进程退出码一致。交互提示只写入 stderr，stdout 保持 JSONL。

## 终态与退出码

| `outcome` | 含义 | 退出码 |
| --- | --- | ---: |
| `completed` | 当前命令完成；任务是否满足目标仍看 `is_complete` | 0 |
| `incomplete` | 命令完成但目标或验证不足 | 1 |
| `denied` | 策略或用户拒绝 | 1 |
| `awaiting_approval` | 需要交互审批，尚未执行 | 3 |
| `backend_unavailable` | 强制隔离后端不可用 | 1 |
| `failed` | 执行、模型或工具失败 | 1 |
| `budget_exhausted` | 模型、工具、输出或修复预算耗尽 | 1 |
| `cancelled` | 用户或宿主取消 | 1 |
| `unknown` / `conflict` | 结果或工作区需要恢复核对 | 1 |
| `invalid_arguments` / `invalid_configuration` | 参数或配置错误 | 2 |

## 非交互规则

没有 TTY 时，补丁和测试命令只生成预览并返回 `awaiting_approval`/退出3；即使显式使用 `--non-interactive` 或伪造 TTY，也不会调用 `confirm` 或 `execute`，没有隐式批准，也没有 `--yes` 绕过参数。隔离后端不可用时不降级到宿主执行。只读 Git 后端不可用属于 `incomplete`/退出1；敏感路径拒绝属于 `denied`/退出1。

## 验收

阶段5A回归覆盖只读、补丁、测试、恢复、后端检查、演示、参数错误、非交互审批、输出封套和退出码。阶段4B的恢复能力继续由 `--inspect`、`--resume` 和 `--reconcile` 提供。2026-11-17 使用绑定 Python 运行器执行全量回归：共307项，306项通过，0失败，1项跳过真实 Docker 隔离；`compileall` 通过。跳过项必须在可信本地 Docker 镜像配置后单独验收。
