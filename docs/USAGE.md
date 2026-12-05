# CodeAtlas 使用指南

[返回中文首页](../README.md) | [English overview](../README.en.md)

以下保留原 README 的详细操作说明。安装和首次启动见首页。

## 模型配置

在 `/settings` 中选择「API Key」，直接粘贴密钥，按 `Ctrl+S` 保存连接并返回对话；也可 `Enter` 暂存后继续编辑其他字段。输入以 `*` 显示，留空保留原密钥，`Esc` 放弃当前输入并返回。密钥不会写入 TOML；系统凭据不可用时会提示仅本次有效。

密钥持久保存使用 Windows 凭据管理器、macOS Keychain 或 Linux Secret Service。非 Windows 安装会带上 `keyring`，固定调用对应系统后端，不使用明文文件后端。Linux 需要可用的用户 D-Bus 会话和 Secret Service（如 GNOME Keyring）；无桌面服务、凭据库锁定或拒绝访问时，保留原保存设置，新配置仅本次有效。环境变量 `CODEATLAS_MODEL_API_KEY` 仍优先于保存的密钥。

- 一次性对话：`codeatlas --chat --persist --prompt "你的任务"`。
- 环境检查：`codeatlas --check`。
- 会话：`/new`、`/sessions`、`/resume`。
- 运行统计：`/metrics` 查看概览与最近任务预算，Enter 展开趋势；统计仅覆盖保留的实际记录。
- 预算超过 80% 时预警；有同一任务的计数和时间样本时显示实测速率，运行中可估算预算耗尽时间。字符数不转换为 token 或费用。
- 解释图：`/explain` 回车后选择中文图类型，支持搜索、↑↓ 选择、Enter 打开、Esc 取消并保留草稿；也可直接输入 `/explain architecture|sequence|state|flow|timeline|trace`。架构页按实际包目录展示模块概览，↑↓ 选择、Enter 逐级查看文件和导入关系、Esc 返回上一级、Ctrl+R 后台刷新；外部与未解析依赖默认收起，编译指令保留在文件详情中。统计仅反映有界扫描结果，静态导入不代表运行时调用；刷新和展开不请求模型。
- 操作状态：`/explain state` 用紧凑中文列表说明允许的转换；成功、失败、已取消和结果未知均为终态。结果未知需要核对，取消不代表撤销已有影响。实际执行记录查看 `/tools` 或 `/session ID`；规则页不请求模型或执行工具，Esc 返回并保留草稿。
- 冲突：`/git conflicts path` 查看 BASE、OURS、THEIRS 与两侧差异；`/resolve ours|theirs|base path` 生成整文件替换草稿，查看 diff 后逐项审批，不会暂存 Git 文件。
- 审批：`/approve` 打开完整操作预览，精确输入 `approve <完整 ID>`；`/deny` 输入可选拒绝原因，Enter 确认、Esc 返回。拒绝原因随工具结果交给 agent，仍按会话策略保存。
- 动效：`/motion` 切换小型运行指示器；空闲、等待审批与静态模式均停止动画计时器。环境变量 `CODEATLAS_REDUCED_MOTION=1` 默认关闭动画。
- 操作结果不明时，菜单提供“检查操作结果”，直接 `/reconcile` 选择关联操作；高级用法保留 `/reconcile session_id operation_id`。
- 查看记忆：`/memory`，搜索：`/memory 关键词`。
- 明确保存：`/remember 内容`；显示保存内容，重复时提示已存在。
- `/memory` 显示稳定编号，搜索只显示匹配条目；用 `/forget #编号` 或 `/forget 完整内容` 删除项目条目。通用条目用 `/forget-global` 删除。专题文件的搜索结果不提供删除编号。
- 通用偏好：`/remember-global 内容`、`/forget-global 内容`。
- 非交互管理记忆：`codeatlas --memory "/remember 内容"`。
- 技能：`/skills` 查看前 12 条短简介；`/skills 关键词` 搜索，`/skills 名称` 查看完整简介和来源，`/skills --diagnostics` 查看目录和异常；`/skill 名称 任务` 手动调用。普通任务由模型根据简介按需选择、加载技能全文。
- 技能目录：个人 `~/.agents/skills/`、当前工作区 `.agents/skills/`；同名时项目优先，`global:名称` 可显式选择个人版本。
- TUI 技能选择：输入 `/skills ` 显示技能菜单，继续输入 `g` 实时筛选名称以 g 开头的技能；`global:g` / `project:g` 可限定来源。↑↓、PgUp/PgDn 浏览全部结果，Tab/Enter 填入 `/skill 来源:名称 `，补充任务后再发送。Esc 保留输入并关闭菜单，随后 Enter 执行上面的查询／详情命令。`/skills --diagnostics` 可直接执行。

文件修改、命令和隔离测试需逐项审批。恢复会话不重放副作用。

本机执行：`codeatlas --execution-mode local`；检查：`codeatlas --execution-mode local --backend-check`。Windows 只用 PowerShell 7（`pwsh.exe`），缺少时显示不可用，不回退到 5.1。可用 `--powershell-executable "C:\Program Files\PowerShell\7\pwsh.exe"` 指定可信路径。安装好的 PowerShell 7 优先，其次查询 PATH；项目不记录 Codex 自带 Shell 的私有路径。

Linux、macOS 与 WSL 内运行时优先 `/bin/bash`，其次查找 PATH 中的 Bash，最后回退 `/bin/sh`。Bash 实测版本、绝对路径与文件指纹进入审批和执行记录；sh 只标注 `POSIX-sh` 兼容性，不伪造版本。模型按实际 Shell 生成命令，sh 回退时只使用 POSIX 语法。每条命令独立运行，不保留上一条的 `cd` 或变量；工作目录使用工具的 `cwd` 参数。Bash 不加载登录、交互配置，并移除 `BASH_ENV`、`ENV`、Shell 选项和导出函数等启动注入变量；依赖 nvm/conda 等工具时，先在启动 CodeAtlas 的环境中准备 PATH。Windows CLI 不自动转入 WSL；Linux 项目应在 WSL 内启动 CodeAtlas。

持久配置在用户 TOML 的 `[codeatlas]` 下设置 `execution_mode = "local"`，可选 `powershell_executable`；对应环境变量为 `CODEATLAS_EXECUTION_MODE`、`CODEATLAS_POWERSHELL_EXECUTABLE`。`disabled` 禁用执行，`docker` 沿用可信镜像和 Docker 启动器；未设置时，有镜像用 Docker，否则禁用。

本机 `run_command(command, cwd=".", timeout_seconds=30)` 先展示完整命令、目录、实际 Shell 版本与路径，再等待批准。超时 1–120 秒，输出最多 12,000 字节；取消、超时和输出超限清理进程树。检测、模型提示、执行使用同一绝对路径，启动器发生变化后需重新检测并审批。普通命令退出成功不会被记录成“测试通过”。本机模式使用当前用户的文件和网络权限，保留开发环境、移除已知模型凭据变量；工作目录限制不构成沙盒，命令仍可能修改项目外文件，变更不能自动回滚。Docker `run_tests` 继续只在容器执行。

Docker 测试保持每轮新容器，探针在可信 bootstrap 中执行。退出诊断和阶段耗时进入回执；控制器崩溃后可用 `--cleanup-container SESSION_ID OPERATION_ID` 或 TUI `/cleanup-container SESSION_ID OPERATION_ID` 预览精确资源，确认令牌后清理并放弃未知结果，禁止自动重跑。用法与固定提交源码依据见 [沙箱执行与恢复](SANDBOX.md)。

配置、会话、长期记忆和执行产物存项目外。旧 Web、检索、部署功能已退出主线。Python 工具通过 ToolSpec 注册；MCP 配置与连接尚未实现。

TUI 正常退出后直接返回终端，不打印 JSON 回执；会话按原配置保存。启动、保存失败或操作结果待核对时，stderr 显示简短提示及恢复所需标识。非交互命令继续输出 JSONL。

TUI 空闲对话页按 `Esc` 返回启动页，再按一次恢复对话；历史和输入草稿保留，发送下一条任务继续当前会话。菜单和子页面优先返回上一级；运行中、等待审批或结果待核对时不会切到启动页。

任务运行期间可继续输入，`Enter` 将普通文本加入后续队列，`Alt+Enter` 仍为换行。输入框上方最多预览两条未发送消息；`/queue` 可上下选择，`Enter` 取回修改（已有草稿保留在其后），`Delete` 删除。当前任务自然结束、清理与保存成功后按顺序执行；报错、取消、预算耗尽、截断或结果待核对时停止自动发送，在队列页按 `Ctrl+R` 明确继续，仍须满足原有恢复限制。

任务输入页运行中按 `Esc` 停止当前任务，保留草稿和未发送消息。队列最多 20 条、共 64,000 字符，slash 命令不会排队；非空时不能新建或切换会话。队列仅在本次进程内存中，退出或崩溃后无法恢复；有待发送消息时 `/exit`、`Ctrl+D` 会先提示，再次确认退出，双 `Ctrl+C` 仍安全退出。

详见 [架构与记忆](ARCHITECTURE.md)。检查：`python scripts/quality_gate.py --report <项目外绝对路径>`。构建使用 `python -m build --outdir <项目外目录>`。
