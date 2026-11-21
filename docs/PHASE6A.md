# 阶段 6A：终端对话层

状态：终端对话、流式输出、工具审批和恢复代码与离线回归已完成；真实模型烟测及真实隔离闭环尚未验收。最终回归结果见 [实施进度](PHASE6A_PROGRESS.md)。

阶段 6A 把一次性 CLI 扩展为持续对话入口，沿用 `codeatlas-cli/v1`。stdout 输出 JSONL，TTY 的模型增量、工具摘要、Diff 和审批提示写入 stderr。写入与测试复用 Policy、Approval、ExecutionGate；隔离后端不可用时停止。

## 交付范围

### 6A-0 协议边界（已实现）

- 模型适配器与 `FakeModel` 共享明确接口。
- 模型消息继续经过 `checked_messages` 和 `parse_response` 校验。
- 模型、工作区、工具注册表和会话状态绑定在一次受控运行中。
- 真实请求默认关闭；未配置端点时不发起网络请求。
- 已配置的模型密钥及可识别凭据字段在增量、事件和持久化历史中脱敏，覆盖跨增量拆分、JSON 和 Authorization 字段。

### 6A-1 OpenAI-compatible 适配器（已实现）

- 通过配置端点、模型名、超时和输出预算发起模型请求。
- 连接失败、认证失败、限流、超时、无效响应和流式中断使用稳定错误码，服务端原始错误正文不直接显示。
- 适配器提供完整响应与 SSE 流式接口，终端 Runner 直接消费增量。工具声明转换为模型协议要求的格式，流式终态和工具消息经过校验。
- 流式行、工具参数、轮数、工具次数与累计输出均有上限；取消时关闭流迭代器。
- 适配器不依赖第三方运行时包，便于在当前 Python 环境中安装。
- 真实 API 烟测必须显式提供端点和凭据，不进入默认回归测试。

### 6A-2 终端对话（已实现）

- `--chat` 提供持续输入、多轮对话、EOF 结束和 Ctrl+C 取消。
- 只读工具首先开放：列文件、读文件、搜索、Git 状态、Git Diff 和规则读取。
- 非 TTY 自动退化为一次 JSONL 调用，不读取审批输入、不隐式批准副作用。
- 显示模型增量、工具调用与结果摘要、耗时、剩余预算、错误和最终状态。

### 6A-3 工具提议与审批（已接入）

- 模型通过注册工具提出补丁或测试，预览操作编号、目标、基准哈希、Diff 或测试计划。
- TTY 仅接受完整的 `approve <operation_id>`。补丁和测试分别审批，每次修复和重测重新审批。
- 非 TTY 不读取审批输入；出现受控提议时只预览，以退出码 3 停止。
- 即使用户批准，聊天内补丁与测试也须通过后端 `ready` 检查。后端不可用、基准变化、审批拒绝或结果未知时停止，后续工具调用标记为延后。
- 修复次数受预算约束。完成报告核验变更、有效测试、后端身份、清理和当前快照；模型返回 `stop` 不能单独证明任务完成。

### 6A-4 持久化与恢复（已接入）

- `--persist` 或 `--state-dir` 启用 SQLite，保存脱敏后的聊天历史与轮数；状态目录须位于目标工作区外。
- 每轮关联独立操作会话，关联在操作执行前落库；聊天会话自身不直接承载副作用操作。
- `--sessions` 列出会话，`--inspect` 查看聊天及关联操作摘要，`--resume` 继续历史。
- 恢复前核对最新聊天工作区快照，并封存关联操作遗留状态。后续合法轮次不应因早期终态快照而被误判为外部修改。
- 旧审批不会恢复，副作用不会重放。回执丢失或执行结果未知时阻止继续，先检查关联操作会话并用 `--reconcile` 核对证据。

## 使用方式

在项目虚拟环境中安装后运行；以下聊天命令要求已配置模型：

```powershell
cd D:/Files/zou/CodeAtlas
.\.venv\Scripts\Activate.ps1
python -m pip install .
codeatlas --workspace C:\work\sample --persist --chat
# 非 TTY 一次性调用
codeatlas --workspace C:\work\sample --chat --prompt "查看入口和测试"
```

真实模型需要在用户配置或环境变量中显式设置完整 Chat Completions 端点和模型名。以下端点为占位符，替换为服务商提供的地址；密钥在仓库外配置到运行环境：

```powershell
$env:CODEATLAS_MODEL_ENDPOINT = "https://example.invalid/v1/chat/completions"
$env:CODEATLAS_MODEL_NAME = "your-model"
codeatlas --workspace C:\work\sample --persist --chat
```

密钥环境变量是 `CODEATLAS_MODEL_API_KEY`。不要把真实密钥写进项目文件、提示词或共享命令记录。没有端点时返回 `model_not_configured`，本地只读命令仍可使用。

会话列表、检查与恢复：

```powershell
codeatlas --workspace C:\work\sample --persist --sessions
codeatlas --workspace C:\work\sample --persist --inspect <SESSION_ID>
codeatlas --workspace C:\work\sample --persist --resume <SESSION_ID>
codeatlas --workspace C:\work\sample --persist --resume <SESSION_ID> --prompt "继续分析"
```

将 `<SESSION_ID>` 替换为实际聊天会话编号。恢复持续对话要求 TTY；自动化调用请同时传 `--prompt`。关联操作编号可从 `--inspect` 或 `chat_turn.operation_session_id` 获取。操作会话核对命令沿用 [阶段4B](PHASE4B.md)。

## 安全边界

- 模型不能直接执行任意 Shell。
- `patch` 和 `run-tests` 仍然经过 Policy、Approval 和 ExecutionGate。
- 聊天内补丁和测试仅在后端 `ready`、本地审批及既有门禁通过后执行。默认回归中的后端替身不代表6B真实隔离验收通过。
- 会话恢复不能盲目重放副作用；恢复前必须重新核对工作区快照。

实际执行前运行 `codeatlas --workspace C:\work\sample --backend-check`。6A实施时尚无可用Docker与可信镜像；这项历史限制已于2026-11-19的[6B真实验收](PHASE6B_PROGRESS.md)补齐。CLI仍不自动安装Docker、拉取镜像或降级到宿主执行。配置参见[安装与配置](PHASE5B.md)和[阶段6计划](PHASE6_PLAN.md)。

## 验收

默认回归使用假模型、请求替身和执行后端替身，覆盖以下边界：

1. 连续输入、流式增量、流式中断、错误分类、输出预算和取消。
2. 非 TTY 提议退出 3，TTY 拒绝、逐项批准和后端不可用。
3. 基准冲突、失败后修复与重测、完成证据及修复预算。
4. 聊天历史持久化、恢复快照、旧审批失效、结果未知阻止恢复且不重放。
5. 跨增量凭据、结构化事件和保存历史的脱敏。

验证命令与最终结果统一记录在[实施进度](PHASE6A_PROGRESS.md)。真实Docker已于6B验收，Web已于6C交付；真实模型缺口由2026-11-20开始的[7A](PHASE7A_PROGRESS.md)继续处理。启动后Web模型设置属于7A新增入口，其内存配置不自动传递给独立CLI进程。
