# CodeAtlas

本项目已从 Wiki/RAG 应用收敛为本地 CodeAtlas，提供受控补丁、审批、SQLite 持久化和恢复核对。阶段6A接入持续终端对话；6B通过可信 Docker、15项隔离探针和8项真实容器验收；6C交付独立 React/Vite Web 控制台，包含任务、流式事件、工具结果、Diff、逐项审批与恢复。另提供全屏灰阶终端界面，支持会话、文件、Git、工具、运行、请求、指标和解释视图。6C全量484项回归通过，真实模型烟测仍待完成。

项目已统一使用 CodeAtlas 名称；旧命令、配置和已有会话的处理见 [名称迁移说明](docs/RENAMING.md)。

7B开发检查使用统一门禁；执行结果与尚未完成的托管CI、真实模型验收见[7B进度](docs/PHASE7B_PROGRESS.md)。在项目虚拟环境安装开发依赖后运行：

```powershell
python -m pip install -r requirements/dev.txt
npm.cmd --prefix console ci
python scripts/quality_gate.py --profile standard
```

普通通道允许登记的8项Docker测试按明确原因跳过，其他跳过或任一步失败均使门禁失败。发布通道先显式配置已核对的`CODEATLAS_SANDBOX_TEST_IMAGE_ID=sha256:...`，再运行`python scripts/quality_gate.py --profile release`；该通道不接受跳过。报告默认写入`quality-summary.json`，可用`--summary`选择项目内的新路径，离线安装烟测可传`--wheelhouse DIR`。门禁不请求模型，不能替代7A真实编码验收。

## 启动

使用 Python 3.12 或更高版本。可直接从源码运行，也可在本地安装控制台入口：

```powershell
python -m pip install .
codeatlas --check
```

安装会引入终端运行依赖 `prompt_toolkit>=3.0.52,<4`；指南针使用随包提供的预计算字符帧，运行时无需 Pillow。未安装时，可从项目根目录使用模块入口 `python -m app.cli.codeatlas`，并先安装声明的依赖。安装后从任意当前目录启动时显式指定目标工作区：

```powershell
codeatlas --workspace C:\work\sample --check
codeatlas --workspace C:\work\sample --tui
python -m app.cli.codeatlas --demo
python -m app.cli.codeatlas --read README.md
python -m app.cli.codeatlas --search "needle" --path app
python -m app.cli.codeatlas --backend-check
python -m app.cli.codeatlas --run-tests app tests --test-start tests
python -m app.cli.codeatlas --patch patch.json --verify-paths app tests --test-start tests
```

`--check` 检查本地环境和配置，不请求模型。`--list`、`--read`、`--search`、`--git-status`、`--git-diff`、`--rules` 提供受限只读操作；`--demo` 演示假模型与未完成终态。

没有显式命令且 stdin、stdout、stderr 均连接终端时，`codeatlas --workspace C:\work\sample` 默认进入 TUI；`--tui` 可显式启动，并要求三路 TTY。显式 `--check`、`--chat` 和非 TTY 调用保留原有路径；管道聊天使用 `--chat --prompt "问题"`。TUI 在发送第一条任务后收起欢迎页；Enter 发送，Alt+Enter 换行，Ctrl+P 或空输入时 `/` 打开命令菜单，`/view` 查看视图入口，`/sessions` 与 `/resume ID` 管理保存会话。运行中可编辑草稿，当前任务结束后才能发送；Ctrl+C 请求取消，Ctrl+D 等待取消清理后退出。完整命令、审批规则和设计交付见 [终端界面说明](docs/design/terminal-ui/DESIGN.md)。

`--backend-check` 检查隔离后端；未配置或未通过检查时保持测试执行禁用并报告原因。`--run-tests` 先显示所选文件清单、哈希、参数和隔离配置；只有交互终端输入完整的 `approve <operation_id>` 才能继续。非交互调用只预览并退出3，审批不会跨进程保留。

阶段6A的 `--chat` 在 TTY 中持续读取输入并显示模型增量、工具摘要和预算；`--chat --prompt "问题"` 用于非 TTY 的一次性调用。先显式配置 `CODEATLAS_MODEL_ENDPOINT`、`CODEATLAS_MODEL_NAME` 及运行环境中的密钥，再启动：

```powershell
codeatlas --workspace C:\work\sample --persist --chat
codeatlas --workspace C:\work\sample --persist --sessions
codeatlas --workspace C:\work\sample --persist --resume <SESSION_ID>
```

聊天可调用只读工具并提出补丁或测试；补丁和测试须逐项本地审批，且聊天执行要求后端检查为 `ready`。后端不可用时停止，模型没有任意 Shell 入口。持久化恢复核对工作区快照、封存旧审批，并在操作结果未知时阻止继续。完整说明见 [阶段6A](docs/PHASE6A.md)。

Web 控制台使用单独入口，安装包已经包含构建好的页面，运行时无需 Node.js：

```powershell
codeatlas-web --workspace D:/Files/zou/CodeAtlas
```

浏览器打开 `http://127.0.0.1:8765`，点击“模型设置”。服务商、API 协议、推理强度、API Key、接口地址和模型名称直接显示，无高级设置。支持 OpenAI Chat Completions、OpenAI Responses、Anthropic Messages 和 Gemini API；预设填入服务商地址，亦可自定义。地址接受基础地址或完整调用地址。“读取模型”只获取列表：一个结果自动填入，多个结果供选择；也可随时手动输入。读取失败不妨碍手动设置，列表不保证所有模型均支持当前协议、工具或推理强度。

密钥仅存当前服务内存，重启需重填；切换地址或协议需提供对应密钥，任务运行期间不能切换配置。保存后选择“真实模型”发送任务，补丁与测试仍分别审批。默认“演示”不请求模型，也可用“手工工具”查看功能。源码入口为 `python -m app.web --workspace .`。Web使用与CLI相同的工作区外SQLite；同一工作区只启动一个服务实例，并避免同时从CLI写入。配置与真实模型验收状态见[7A实施进度](docs/PHASE7A_PROGRESS.md)，其余使用方式见[阶段6C](docs/PHASE6C.md)。

`--patch` 接受不超过16000字节的 JSON，修改项包含相对 `path`、原文件 `base_sha256` 和完整新 `content`，仅修改已有 UTF-8 普通文件。Diff 预览、写入和验证测试分别审批；基准变化阻止覆盖。缺少有效测试证据时报告未完成，详见 [阶段3记录](docs/PHASE3.md)。

CLI 输出阶段5A的稳定 JSONL 封套，交互提示写入 stderr。统一渲染器消费审批、操作结果、聊天增量和终态事件：TTY 中在 stderr 展示进度、Diff 摘要、审批提示和错误上下文，stdout 仍保持机器可消费的 JSONL；非 TTY 不输出装饰性文本。TUI 绘图同样写入 stderr，退出时 stdout 只输出一条 chat 终态事件。退出码0表示当前命令完成，1表示未完成或运行终止，2表示参数、配置或持久化错误，3表示等待审批。预览不代表执行，编码目标仍须通过完成报告核验；详见 [CLI契约](docs/PHASE5A.md) 和 [阶段5C记录](docs/PHASE5C.md)。

Runner 默认允许2次修复；每次成功修复补丁计入预算，并需要新的审批。完成报告核验实际变更、有效测试、后端身份、清理和当前快照，模型 `stop` 不等于完成。

需要持久记录时显式提供工作区外的状态目录，例如：

```powershell
python -m app.cli.codeatlas --workspace C:\work\sample --state-dir C:\work\agent-state --read README.md
python -m app.cli.codeatlas --workspace C:\work\sample --state-dir C:\work\agent-state --patch C:\work\patch.json
```

`state.sqlite3` 保存 Session、Event、Checkpoint、Operation 和 Receipt 的受限摘要。聊天另存脱敏后的消息历史与轮数以便恢复。执行意图先提交，回执失败返回 `unknown` 并冻结入口；操作记录不保存文件正文或完整 Diff，已配置密钥及可识别凭据字段在聊天历史与事件中脱敏。

TUI 默认启用持久化，其他 CLI 入口默认使用内存；显式 TOML 配置、`CODEATLAS_PERSIST=false` 和 `--no-persist` 可覆盖 TUI 的默认值。`--persist` 启用持久化，`--state-dir PATH` 指定工作区外目录，`--no-persist` 可强制关闭。默认路径为平台状态根下的 `codeatlas/workspaces/<SHA-256(规范工作区路径)>`。CLI 的 `--sessions` 列出会话，`--inspect` 查看摘要，`--resume` 重捕获快照并封存遗留状态；聊天可在 TTY 中或带 `--prompt` 继续。TUI 内使用 `/sessions`、`/resume ID`、`/recover ID` 和 `/reconcile session operation`。恢复与核对均不恢复审批或重放副作用。详见 [恢复说明](docs/PHASE4B.md) 和 [安装配置说明](docs/PHASE5B.md)。

## 配置

配置优先级：命令行 > 环境变量 > TOML > 默认值。用 `--config FILE` 或 `CODEATLAS_CONFIG` 选择配置；默认位置是 Windows 的 `%APPDATA%\codeatlas\config.toml`，或其他平台的 `$XDG_CONFIG_HOME/codeatlas/config.toml`、`~/.config/codeatlas/config.toml`。配置使用 `[codeatlas]` 表及已知键，不自动加载工作区 `.env`。TOML 相对路径按配置目录解析，CLI 和环境变量相对路径按启动目录解析。

示例：

```toml
[codeatlas]
model_name = "codeatlas"
workspace = "C:/work/sample"
persist = true
```

`--workspace` 默认当前目录。配置路径规范化为绝对路径后执行路径策略。可选环境变量：

- `CODEATLAS_MODEL_ENDPOINT`：与所选协议对应的完整调用端点；Gemini 使用 API 基础地址。`--chat` 未设置时拒绝真实请求。Web 设置会自动补齐调用路径。
- `CODEATLAS_MODEL_PROTOCOL`：`openai_chat`（默认）、`openai_responses`、`anthropic_messages` 或 `gemini`；CLI 和 Web 启动亦支持 `--model-protocol`。
- `CODEATLAS_MODEL_NAME`：模型名称，默认 `codeatlas`。
- `CODEATLAS_MODEL_REASONING_EFFORT`：可选推理强度；默认不发送参数，由服务商决定。原生协议按模型支持映射，不支持的强度会报配置错误，可改回默认。
- `CODEATLAS_MODEL_API_KEY`：可选的运行环境密钥，仅通过对应协议的认证请求头发送，不加入 URL，不写入配置、事件或状态库。
- `CODEATLAS_MODEL_TIMEOUT_SECONDS`、`CODEATLAS_MAX_MODEL_TURNS`、`CODEATLAS_MAX_TOOL_CALLS`、`CODEATLAS_MAX_OUTPUT_CHARS`：运行预算。
- `CODEATLAS_CONFIG`、`CODEATLAS_WORKSPACE`、`CODEATLAS_STATE_DIR`：配置文件、工作区、状态目录。
- `CODEATLAS_PERSIST`：`true`/`false` 或 `1`/`0`；CLI `--persist`/`--no-persist` 优先。
- `CODEATLAS_SANDBOX_IMAGE_ID`：管理员预先准备并信任的本地 Linux 镜像完整 ID，格式为 `sha256:` 加64位小写十六进制。镜像应在 `/usr/local/bin/python3` 提供 Python 3.12+ 和标准库；不自动拉取或安装。
- `CODEATLAS_DOCKER_EXECUTABLE`：可选的可信 Docker 启动器绝对路径，必须位于目标工作区外；Windows 仅接受 EXE。默认只检查标准安装位置。

不要把密钥写入仓库或日志。路径策略默认拒绝 `.env`、凭据、私钥和 `.git` 内容。快照遇到敏感文件、链接或特殊文件时拒绝整个提议；建议显式选择 `app tests` 等最小目录。

执行要求可信 Linux Docker、seccomp 和资源限制。测试在非 root、断网、无宿主挂载、只读根文件系统的临时副本执行，不回写源码。后端不可用时禁止宿主执行；清理无法确认时返回 `unknown`。

`--backend-check` 还会运行实际受限探针，核对 Python、权限、文件系统、网络和资源限制；`runtime` 记录客户端、daemon、Python 版本和探针结果，执行回执保留受限摘要。可信镜像准备、登记和操作步骤见 [阶段6B](docs/PHASE6B.md)，镜像配方见 [sandbox/Dockerfile](sandbox/Dockerfile)。

完整 JSON 输出超限返回 `output_budget_exhausted`；Runner 累计输出预算并向工具传递取消。

## 目录

```text
app/
├── core/       配置、路径、上下文预算和事件记录
├── runtime/    模型与消息协议
├── harness/    任务状态、Session、SQLite 持久化、检查点、恢复核对和同步循环
├── tools/      只读工具、受控补丁与隔离测试提议入口
├── policy/     路径、授权和单次审批策略
├── execution/  快照、执行门禁、有界进程与 Docker 后端
├── cli/        `codeatlas` / `python -m app.cli.codeatlas`（含 TUI 路由、`--chat` 和 JSONL 契约）
├── tui/        全屏终端、视图与输入、单工作线程桥接、预计算指南针和字标资源
└── web/        本地 Web 服务与随包提供的静态控制台
tests/          阶段0至6C、TUI 和打包测试
sandbox/        需显式指定可信基础镜像的 Dockerfile
docs/           各阶段实施与验收记录
data/           保留的知识库数据
```

## 验证

此前运行错误与 Git 测试环境修复见 [回归错误修复与验收记录](data/docs/CodeAtlas回归错误修复与验收记录.md)；6A 本轮最终回归与安装验证见 [6A 进度记录](docs/PHASE6A_PROGRESS.md)，交付内容见 [6A 知识库记录](data/docs/CodeAtlas阶段6A实施记录.md)。

```powershell
python -m unittest discover -s tests -v
python -m compileall -q app tests
python -m pip wheel --no-deps --no-build-isolation . --wheel-dir .tmp-wheel
```

真实容器隔离测试默认跳过；显式设置 `CODEATLAS_SANDBOX_TEST_IMAGE_ID` 为可信本地镜像 ID 后运行 `python -m unittest tests.test_docker_isolation -v`。8个场景覆盖宿主文件与凭据不可见、只读根文件系统、断网、资源预算、容器写入不回写、逐项审批修复重测、拒绝与冲突、超时/取消/输出超限清理以及回执丢失恢复。显式启用后后端不可用应失败；普通单元测试不能代替真实验收。2026-11-19 使用固定摘要的 Docker 官方 Python 镜像完成8项真实验收，全部通过且退出0；本次真实启用的全量432项全部通过、0跳过，修复版安装包跨目录健康检查及成功/预期失败worker计数复验通过，独立核对无残留容器。本次采用现有镜像登记路线，仓库 Dockerfile 未实际构建。完整证据见 [6B 进度记录](docs/PHASE6B_PROGRESS.md) 和 [知识库记录](data/docs/CodeAtlas阶段6B实施记录.md)。

阶段6A使用独立模型适配器、持续消息历史及受控工具提议；真实请求、凭据、流式协议和工具错误受预算与事件契约约束。交互层不改变 Policy、Approval 或 ExecutionGate。真实模型烟测、6B 隔离验收和 6C Web 控制台分别跟踪，详见 [阶段6计划](docs/PHASE6_PLAN.md)。阶段0没有 Git 仓库，因此 `.migration-backups/phase0-20261116/` 保存了修改前的源码工程快照和 SHA-256 清单。该快照不包含数据、`.env`、凭据或私人数据库。知识库数据继续保留。
