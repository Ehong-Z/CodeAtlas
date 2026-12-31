# CodeAtlas 使用指南

[返回中文首页](../README.md) | [English overview](../README.en.md)

以下保留原 README 的详细操作说明。安装和首次启动见首页。

## 模型配置

在 `/settings` 中选择「API Key」，直接粘贴密钥，按 `Ctrl+S` 保存连接并返回对话；也可 `Enter` 暂存后继续编辑其他字段。输入以 `*` 显示，留空保留原密钥，`Esc` 放弃当前输入并返回。密钥不会写入 TOML；系统凭据不可用时会提示仅本次有效。

密钥持久保存使用 Windows 凭据管理器、macOS Keychain 或 Linux Secret Service。非 Windows 安装会带上 `keyring`，固定调用对应系统后端，不使用明文文件后端。Linux 需要可用的用户 D-Bus 会话和 Secret Service（如 GNOME Keyring）；无桌面服务、凭据库锁定或拒绝访问时，保留原保存设置，新配置仅本次有效。环境变量 `CODEATLAS_MODEL_API_KEY` 仍优先于保存的密钥。

- 一次性对话：`codeatlas --chat --persist --prompt "你的任务"`。
- 环境检查：`codeatlas --check`。
- 会话：`/new`、`/sessions`、`/resume`。
- 日志：CLI 使用 `--logs SESSION_ID` 只读查询已持久化事件；可用 `--log-type` 过滤类型，`--log-limit` 限制返回数量。查询不会恢复会话、批准权限或重放副作用。
- 运行统计：`/metrics` 查看概览与最近任务预算，Enter 展开趋势；统计仅覆盖保留的实际记录。
- 请求用量：`/usage` 查看本任务、模型、子 Agent 和 UTC 今日/近 7 天/近 30 天的已确认 Token、完整性及耗时；宽屏页脚显示本任务已确认 Token。
- 文件与测试：`/changes` 查看任务前已有修改、期间出现的修改和未知归属；`/tests` 重新核对被测路径快照，相关变化标为过期。Diff 使用 `/git diff`，有界输出使用 `/tools`。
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

## Plan Mode

CLI 聊天与 TUI 使用同一套计划状态和执行循环：

1. 输入 `/plan 修复目标` 开始只读调查。模型只可调用 manifest 明确允许规划的只读工具；补丁、命令、隔离测试和未声明的扩展工具在执行层拒绝。
2. 输出包含目标、步骤与依赖、角色、路径、能力、验收、风险和预算的版本化 JSON。`/plan show` 查看版本历史、修改原因和变更字段。
3. 核对内容后，发送结果中的 `/plan execute <版本> <完整 SHA-256 摘要>`。仅接受当前版本；模型文本不能代替用户命令。计划批准仍需随后逐项批准补丁和测试。
4. 执行结束进入复盘状态，沿用现有 Diff、测试回执和完成报告。普通后续消息继续只读规划并生成新版本；再次执行必须显式批准。`/plan cancel` 退出计划模式，保留历史和已执行结果，后续普通聊天恢复原有工具审批流程。

“先规划，不执行”也可触发只读规划。没有计划时 `/plan` 显示状态；创建计划需附目标。模型计划 JSON 不完整、预算超限或路径无效时保持只读，不以自然语言答案自动开始执行。计划最多保存 32 个版本。

首版只有 `main` 角色，执行能力限于 `propose_patch` 与 `run_tests`。`paths` 同时约束补丁路径和测试快照范围；目录包含其后代，文件仅匹配自身。读取调查仍在原授权工作区范围内。本机命令不能提供这些文件范围保证，因此计划执行阶段不开放 `run_command`。

预算为每次显式执行的模型轮数、工具调用数、输出字符数和修复次数，不能高于宿主配置。这些是程序调用预算，不是 Token 或美元硬限额；本次功能验证使用假模型，不产生真实模型调用费用。

启用持久化后，计划与聊天历史在同一 SQLite 事务中保存，保留版本摘要和修改原因，并沿用工作区快照核对和修订号冲突检查。恢复执行中的计划时退回待批准，不恢复执行授权、不重放补丁；此前已执行操作仍按原回执恢复与核对。

## 工具 manifest 与启停

`ToolSpec.manifest()` 提供版本、输入 schema、能力与审批边界、结果/错误契约、计划/子 Agent 使用声明、健康检查与测试入口。`registry.manifests()` 查看登记信息；`registry.registry_boundary_check()` 检查实际注册边界是否匹配。边界检查不是 Docker 或 Shell 可用性检测，执行后端仍使用原有检查。

工具仍显式注册，不从任意目录自动加载。声明不会授予权限；规划许可还要求完整只读边界，扩展工具默认不允许规划和子 Agent 使用。

### CLI/TUI 子任务命令

两个终端入口共用 `TaskCommands` 与 `ChatRunner.run_tasks()`，不增加模型循环，也不向模型提供分派工具。

1. 使用 `/plan 目标` 发布完整计划，通过 `/plan show` 核对当前版本和摘要。
2. 使用 `/tasks create <JSON 数组>` 创建任务描述。数组元素为 `TaskSpec.export()` 的完整对象，包含父任务、验收条件、依赖、角色与模型、路径、独立 worktree、完整基线提交及计划版本和摘要。
3. 使用 `/tasks show` 查看状态、依赖、候选及调用计数。TUI 的 `/tasks` 同时打开实时任务页，运行中也可查看。
4. 输入 `/tasks run <计划版本> <完整摘要>` 批准当前计划并启动批次。补丁、测试、候选提交、候选准备与结果验收分别显示提案，输入 `approve <完整操作 ID>` 才批准。模型结论不能替代人工核对验收条件和测试回执。
5. `/tasks cancel` 取消整批；CLI 运行中使用 Ctrl+C，TUI 也支持 Ctrl+C。保留工作区和已发生的操作，空闲时取消只将未启动任务标为 `cancelled`。
6. 恢复原聊天会话后，核对计划，再输入 `/tasks resume <计划版本> <完整摘要>`。仅继续持久化的 `pending` 任务；完成任务需重新核验与人工验收。已开始、等待审批或中断的任务不会自动重跑，其依赖会阻断。

最小只读任务描述示例；将占位符替换为 `/plan show`、当前配置及已准备的干净 linked worktree 的实际值：

```text
/tasks create [{"task_id":"inspect","parent_task_id":"batch-1","goal":"读取 app/calculator.py，报告加法实现","acceptance":["报告实际读取的实现与文件路径"],"depends_on":[],"role":{"name":"explore","model":"当前模型名","tools":["read_file"],"budget":{"max_model_turns":2,"max_tool_calls":2,"max_output_chars":2000,"max_repair_attempts":0}},"read_paths":["app"],"write_paths":[],"workspace":"C:/评测目录/linked-worktree","baseline_commit":"完整基线提交ID","plan_version":1,"plan_digest":"完整计划摘要"}]
```

此入口要求 worktree 已存在，保留宿主自动创建与清理接口；不会因导入 JSON 创建目录或运行模型。测试、审查任务还需固定 `candidate_commit` 或通过 `candidate_from` 绑定同批写任务，并声明依赖。
所有子任务仅允许当前配置模型的新实例，工具仍受角色、宿主启停、计划范围和聚合预算约束。每个会话只保存一个批次；下一批使用新会话，避免覆盖旧证据。不提供逐个任务取消、自动重试或模型自行分派。
非交互 `--chat --prompt "/tasks show"` 输出 JSONL；审批不可用时不自动通过。创建和查看不产生模型请求；`run` / `resume` 会调用真实配置模型，调用预算不是美元硬限额。

可信宿主可通过 `TaskCommands.accept_saved_delivery` 接入中断前已经保存的编码交付，不能由模型调用。宿主必须提供原始审批事件完整载荷、候选提交、路径快照摘要及持久化归档回调。入口匹配数据库中原始事件的摘要，核对任务、计划、干净 worktree、候选改动范围和快照，并要求新的逐项人工批准；批准后再次核验。归档回调须先可靠保存原始记录、原始预览及新接入记录，返回 `True` 才更新任务状态。归档失败或文件变化时不接入。原始 turn 的 `incomplete` 和费用预留保留；编码交付验收不代表测试通过，也不恢复执行授权。后续仍需重新批准计划并使用 `/tasks resume`，不会重跑编码。

只读测试任务只有在宿主当前工具范围允许 `run_tests`、且不允许工作区写入或本机命令时，才可不提交补丁而完成。完成仍要求实际执行至少一项测试、退出码为零、清理确认、后端身份与当前快照一致；不代表业务语义或完整覆盖已获证明。允许写入的任务仍要求已验证补丁和净变更。测试操作及结果验收仍需分别审批。

`/tasks stats` 只读显示子任务已报告的输入、输出、缓存 Token、模型耗时、工具审批等待及整批预留调用预算。
Token 来自模型响应的 `prompt_tokens`、`completion_tokens`，缓存读取识别 `prompt_cache_hit_tokens` 或 `prompt_tokens_details.cached_tokens`，不按字符估算。缓存是输入 Token 的子集，不重复相加；未报告缓存时按普通输入估价。
流式响应沿用同一统计。缺失、非法或尚未支持的供应商 usage 格式计为未知；只累计可验证部分。
运行中每次模型请求开始与结束都保存统计；崩溃、取消或旧记录缺少统计时保留已知部分，不能把未报告请求按零 Token、零费用处理。
恢复已完成任务不再次累计 Token；原任务调用预算仍整批预留，不因恢复而返还。

显式提供供应商单价与本批比较预算，可生成美元估价：

```text
/tasks stats {"input_usd_per_million":"1","output_usd_per_million":"4","cached_input_usd_per_million":"0.02","budget_usd":"6"}
```

价格与预算必须为十进制字符串。报告包含单价快照、已报告用量估价；用量不完整时，总费用与预算余额为 `null`。
这是当前会话子任务的费用报告，不包括协调 Agent、其他会话和历史评测；不构成供应商账单或美元硬限额，`budget_enforced=false`。负余额表示已报告估价超过比较预算。
`host_approvals` 单独统计当前父会话已记录的操作决策等待，含补丁、测试、候选准备和人工验收。它与各任务工具审批耗时有重叠，不能相加；旧审批缺少耗时的记录不会补造数值。

启用 SQLite 后，批状态与计划原子保存；各工作区的操作数据库位于主状态目录的 `task-operations/<工作区摘要>`。CLI `/tasks show` 输出 `operation_sessions`，列出工作区、操作会话和状态目录，供原有检查、核对命令使用。
父会话恢复会检查关联的子任务操作记录；数据库缺失或操作结果未知时阻止恢复，不把缺失数据当作成功。应以该子任务的 `--workspace`、`--state-dir` 和会话 ID 使用原有恢复命令核对，不能对主数据库执行子任务核对。审批事件保留操作 ID、决策与预览摘要；完整补丁、测试回执留在对应操作数据库。
未启用持久化时，任务状态仅在当前进程可用。CLI/TUI 此入口不自动整合或回退，也不撤销外部副作用。

### 宿主分派子任务

Python 宿主可调用 `ChatRunner.run_tasks(tasks, parent_task_id=..., execute_command=..., model_factory=..., registry_factory=..., accept_result=...)`。
`tasks` 使用 `app.agent.tasks.TaskSpec`，`execute_command` 为用户对当前计划批准的 `execute <版本> <完整摘要>`；批准计划不代替补丁或测试审批。
`model_factory(model_name)` 返回该模型配置的新实例，`registry_factory(task)` 返回绑定任务工作区的新注册表。
`accept_result(task, turn)` 仅在宿主验证成果后返回 `True`；`approval_handler(task, preview)` 负责向用户展示具体操作，不能让模型代替用户批准。
可通过 `on_state(state)` 保存脱敏状态，通过 `cancelled()` 取消；直接使用 `TaskScheduler` 的宿主也可调用 `cancel()`。
状态保存异常会停止分派，不自动重跑。子任务预算应使用扣除协调 Agent 开销后的剩余额度。

宿主需先准备真实、干净且基线匹配的同仓库 linked worktree。写任务不能使用主工作区，测试和审查需固定 `candidate_commit`。
最多并发两个任务；同一工作区串行。CLI/TUI 子任务入口见上节；整合仍由可信宿主单独执行。
内部 Git 身份核验支持 linked worktree，原 `git_status` / `git_diff` 观察工具仍保留布局限制。

宿主可使用 `app.agent.worktree_lifecycle` 管理工作区：
`task_worktree_path(directory, workspace=..., task_id=...)` 生成含仓库摘要和任务 ID 的稳定目录名；
`create_worktree(workspace, target, baseline_commit, task_id=..., approve=...)` 在审批后创建 detached linked worktree；
`remove_worktree(workspace, target, approve=...)` 在审批前后核对身份及清洁状态，再通过 Git 删除。
`approve(preview)` 必须由可信宿主取得用户逐项批准后返回 `True`，模型不能调用这些接口或代替用户批准。
创建拒绝重叠目录、已存在目标、基线漂移；失败现场保留供核对，不强制删除。
清理拒绝主工作区、脏文件、未跟踪或忽略文件，以及尚未与主工作区 HEAD 相同的候选提交；不支持强制清理。
Git hooks 被禁用；过滤器、include 和未支持的仓库配置会拒绝执行。
`ChatRunner.run_tasks(..., managed_directory=项目外目录, worktree_approval=逐项审批回调)` 自动完成目录命名、创建、调度及成功后的安全清理。
返回 `{"batch": 原调度报告, "worktrees": 生命周期结果}`；未使用 `managed_directory` 时返回结构保持不变。
直接宿主可调用 `run_managed_tasks(scheduler, tasks, directory=..., parent_task_id=..., execute_command=..., approve=...)`。
托管批次先检查计划、路径、依赖和总预算，再创建各任务目录；拒绝已存在的同名目录，恢复使用原批次及现有 worktree。
只有成功且没有未整合提交、未提交改动、忽略文件或未跟踪文件的任务工作区会进入清理审批。
失败、取消、拒绝清理或身份冲突均保留现场。部分创建失败也保留已经创建的目录，按稳定任务路径检查后处理。
清理后不能再恢复该任务工作区；报告仍保留候选和状态证据，不宣称可重新执行。未整合的候选默认保留。

测试、审查可使用 `candidate_from="编程任务 ID"`，同时在 `depends_on` 声明该任务，形成同批交接链。
来源必须是同一基线上的编程或文档写任务；交接后的测试、审查只读，不能修改候选文件。
宿主通过 `checkpoint_candidate(task, turn)` 对已验收的写任务生成检查点，返回完整提交 ID。
该回调只在写任务验收后调用；宿主必须先取得提交授权，调度器本身不调用 `git add` 或 `git commit`。
提交后核验 worktree 清洁、提交继承基线、改动仅位于写路径，而且提交操作没有改变已验收文件。
`prepare_candidate(task)` 可由宿主将后继的独立 worktree 准备到 `task.candidate_commit`；宿主仍负责相应操作授权。
宿主可选择 `ChatRunner.run_tasks(..., candidate_approval=逐项审批回调)`，复用内置 checkpoint 与候选准备，无需自写 Git 回调。
不能同时传入自定义 `checkpoint_candidate` / `prepare_candidate`。操作只在独立 detached worktree 执行，提交前要求暂存区为空，审批绑定路径、Diff、快照及新增文件内容；不推送远端。
内置提交支持写范围内已有文件修改和新增文本文件；删除路径、二进制新增文件或超过预览限额时拒绝，保留现场。
`app.agent.integration.integrate_candidate(workspace, batch, writer_id=..., target=独立新目录, approve=..., accept_evidence=..., validate=..., on_state=...)` 是可信宿主整合入口。
`batch` 使用调度器原报告；托管批次传入返回值的 `batch` 字段。必须有同一候选、同一计划和父任务的成功编程、测试、审查记录，宿主 `accept_evidence(task, record)` 还需核对真实测试回执及审查结论。
先在新 worktree 快进候选，再由 `validate(path, candidate)` 执行独立整合验证；该回调必须自行取得测试等操作授权，返回严格 `True` 才通过。
最后展示完整 Diff，单独取得 `integrate_candidate` 操作批准，重新核对主目录清洁及原基线，再快进主目录。
主目录可保留 `.venv` 等忽略文件；快进使用 `--no-overwrite-ignore`，候选若会覆盖这些文件则中止，保留用户数据。
`on_state(record)` 必须持久化状态，否则抛错阻止后续操作；状态含 creating、integrating、validating、awaiting_approval、applying、completed 或 preserved。
崩溃后不得自动重放：核对主 HEAD、候选、整合目录和持久化记录，未知结果保留。失败、拒绝及成功后的整合目录均保留，清理由独立生命周期审批处理。
当前整合只支持一个经过测试与审查的快进候选。主目录脏、基线漂移或分叉时阻止整合；不自动解决冲突，不自动执行回滚。
整合返回并持久化 `codeatlas-integration/v1` 记录，包含主工作区、目标分支、原基线、候选、实际改动路径及已写入文件的哈希、大小和模式，供独立回退核对。
可信宿主调用 `app.agent.rollback.rollback_integration(workspace, integration, target=独立新目录, approve=..., accept_record=..., validate=..., on_state=...)` 回退已完成整合。
`accept_record(record)` 必须核对真实持久化整合记录，不能信任模型或用户粘贴的任意字典；旧版缺少绑定信息的记录拒绝自动回退。
流程分别审批新建 worktree、`rollback_checkpoint`（仅恢复任务路径并创建撤销提交）、验证后 `apply_rollback`（快进原分支）。验证回调需自行取得测试权限。
回退保留已有提交历史及无关后续提交。主目录必须无暂存、未提交或未跟踪改动；发现任务路径后续提交，即使内容后来改回，也停止自动回退。
`RollbackConflict.details` 及持久化记录的 `conflict` 提供受影响路径、后续提交、脏状态和当前差异，交给用户核对，不强行覆盖。
成功恢复旧文件并删除任务新增文件；失败、拒绝、取消或结果未知均保留 worktree、Diff、撤销提交及阶段记录，不自动清理或重放。
`inspect_rollback(workspace, record)` 只读核对回执，返回 applied、not_applied、diverged 或 unknown，以及当前脏状态；不恢复批准，applied 仅表示提交已落地，不代表重新通过测试。
回退记录同样经 `on_state` 由宿主持久化；CLI/TUI 暂无整合与回退操作入口。文件回退不撤销数据库写入、网络请求、依赖安装等外部副作用。
之后调度器重新核验身份、完整提交 ID 和清洁状态，才允许模型或测试运行。
未提供准备回调时，宿主需自行提前准备；缺少来源提交、候选不一致或工作区仍在旧提交时，后继不会运行模型。

CLI/TUI 现有聊天持久化保存子任务批状态、候选 ID、验收快照和计数，与计划共用 SQLite 事务及修订冲突检查。
Python 宿主通过 `ChatRunner(task_batch=conversation.task_batch, on_task_change=conversation.save_task_batch, ...)` 接入同一存储。
恢复使用 `runner.run_tasks(None, resume=True, accept_recovered=..., ...)`，其余工厂、计划执行命令和审批回调仍需提供。
直接调度器入口为 `TaskScheduler.resume(state, parent_task_id=..., execute_command=..., accept_recovered=...)`。
恢复需要重新批准当前版本计划；`accept_recovered(task, record)` 必须由宿主重新核对已完成证据，不能仅信任模型答案。
已完成任务重新核验提交、清洁状态和快照，不重跑；只有持久化为 `pending` 的任务可以继续。
启动前先持久化 `running`，因此崩溃时处于运行或等待操作审批的任务转为 `interrupted`，其依赖阻断。
不恢复旧操作批准、不重放补丁或测试；中断任务需核对结果，另建任务并重新批准后才能重试。
整批任务的原预算仍全部预留，已完成及中断任务额度不返还；未知计数保持未知，不按零消耗处理。
SQLite 会排序 JSON 键，恢复时按依赖重建顺序，拒绝缺失依赖、循环及损坏契约。

用户 TOML 配置可限制聊天 Agent 启用工具：

```toml
[codeatlas]
enabled_tools = ["list_files", "read_file", "search_text", "rules", "git_status", "git_diff", "propose_patch", "run_tests"]
```

省略时保持原工具集合，空数组禁用全部工具。环境变量 `CODEATLAS_ENABLED_TOOLS` 使用逗号分隔名称，空字符串禁用全部；环境优先于 TOML。禁用工具既不提供 schema，也不可通过猜测名称调用；未知或当前后端未提供的名称报错。此配置限制聊天工具，不改变用户直接调用的 CLI 操作。启用工具仍受原策略和逐项审批限制。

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


受控恢复准备：`/tasks recover <来源任务 ID>`。该命令返回独立会话与新计划；打开返回的会话后，按其版本与摘要批准执行。它只支持有候选与快照证据的 interrupted 只读任务。CLI/TUI 共用 TaskCommands 和恢复预算实现。普通 `/tasks resume` 不重试已开始任务。

通过 `--recovery-budget-file <JSON 路径>`、`CODEATLAS_RECOVERY_BUDGET_FILE` 或用户 TOML 的 `recovery_budget_file` 接入既有共享账本。TOML 相对路径以配置文件目录为基准。账本必须事先存在，位于主工作区和任务 worktree 之外；更换会话或状态目录不创建额度。未配置、损坏、来源未绑定或余额不足时拒绝恢复；准备和查看不修改账本。

账本保留已有 `calls`、失败费用和未知预留，不自动清零或退还。以下只展示格式；原调用必须完整保留。`source_runs` 的键为来源会话 ID，值对应原 `calls[].run_id`；`charged_usd` 包含已知费用和未知预留，不能填零绕过消耗。

```json
{
  "currency": "USD",
  "rates_per_million": {"input": "1", "output": "4", "cached_input": "0.02"},
  "single_run_limit": "1",
  "batch_limit": "6",
  "calls": [{"run_id": "original-run", "charged_usd": "0.40", "status": "unknown_retained"}],
  "recovery_policy": {
    "model_endpoint": "https://provider.example/v1/chat/completions",
    "model_name": "configured-model",
    "model_protocol": "openai_chat",
    "source_runs": {"source-session-id": "original-run"},
    "request_limit_usd": "0.03",
    "max_output_tokens": 2048
  }
}
```

当前只支持端点、模型、协议完全匹配的 `openai_chat` 恢复预算。恢复审批显示账本、原运行、额外预留、每请求上限和输出 Token 上限。额外预留为任务最大模型轮数乘每请求上限，与原占用一起检查单次和整批额度。多进程通过账本目录的现有账户级锁串行写入，再原子替换并保存。已预留尝试不能再次授权；进程退出后仍保留占用，新尝试另预留。

恢复模型使用非流式计费包装，每次请求先持久化记录，再调用原适配器并传递 `max_tokens`。输入预估用 JSON 字节数加 4096 余量，输出用 Token 上限；预估超额或次数用尽时不发请求。超时保留未知记录；usage 缺失、非法、超过预估或输出上限时暂停账本，响应不进入后续工具执行。已报告费用超过总预留时上调账本占用。原预留仍保留，异常需人工核账，不自动释放。

这是基于用户单价和请求预估的本地准入控制，无法保证供应商计费、隐藏用量或 tokenizer 与估算一致，也不是供应商账户硬限额。需要绝对实扣上限时，仍须在供应商账户配置限额。包装仅覆盖新恢复尝试，不覆盖普通聊天、原任务或其他进程调用；这些费用须先计入同一账本。并发写入者必须使用同一账本目录及账户级锁协议；使用旧外部评测脚本或人工核账时先停止产品恢复运行，不能混用不同锁协议并发写入。直接 Python 宿主仍可提供可信 `recovery_budget` 回调，并负责约束实际模型请求。

### 独立验收宿主

源码中的 `scripts.acceptance_host.AcceptanceHost` 为专门批准的独立验收提供接入层，不是普通聊天的自动计费开关。状态目录必须已存在，位于评测工作区之外。宿主的 `approve` 接收含 `action` 的预览，只能由人工决策适配器返回严格的 `True`；不能使用自动同意回调进行真实验收。

在已批准的共享账本策略 `source_runs` 中，先把本次来源会话绑定到真正全新的 run_id，保留所有历史记录。调用一次 `host.original_model(raw_model, config, source_session_id=conversation.session_id)`，会先显示预算预览并请求批准，再为至多 18 次原始调用预留费用。将同一个返回对象作为 `TaskCommands(..., model_factory=lambda: metered_model)` 的返回值，编码、测试和审查共享调用次数与总预留，不要每个子任务重新创建包装。恢复尝试仍使用 `RecoveryBudget` 并绑定该原始运行，不得把原始包装再次作为恢复包装的底层模型而重复计费。

原始与恢复入口复用相同账本锁、预留和响应后计费检查。已存在任何记录的 run_id 不能重新作为原始运行；已开始的宿主阶段不能直接重放。某次请求费用未知或仍在执行时，同一预留不能继续发请求，需要核账或另行批准恢复尝试。原始预留、恢复预留始终计入同一个单次和批次上限。

推荐将 `host.model_factory(model_settings.build_model, config, conversation)` 作为 `TaskCommands` 的 `model_factory`，并传入 `recovery_budget=RecoveryBudget(config, conversation.workspace)`。工厂在原始会话中只创建一个共享计量对象；恢复会话返回原始适配器，由 `TaskCommands` 的恢复计量包装，避免双重预留或重复计算同一调用。工厂不会替代计划与恢复授权检查。

`host.integrate(batch, writer_id=..., target=..., accept_evidence=..., validate=...)` 复用候选集成检查并持久化每个阶段。`accept_evidence` 必须认证同提交的编码、测试和审查证据，`validate` 必须另行审批并验证真实隔离测试；接口不提供默认通过回调。`host.rollback(target=..., accept_record=..., validate=...)` 只接受宿主已保存的 completed 集成记录，另行认证记录、审批逆向提交及回滚。`host.inspect()` 只核对回滚回执，不恢复授权或重复副作用。异常与中断保留现场，不能删除状态文件后当新阶段重跑。

宿主接入层不负责建立评测仓库、发布计划或自动发起任务。实际运行前仍须绑定计划版本、候选、路径与可信验证回调，并按逐项审批规则执行。回滚到含缺陷的原始基线时，验收应核对恢复哈希及预期失败，不能要求或伪造功能测试通过。

`scripts.prepare_acceptance` 提供固定 calculator 夹具的现场准备入口：从项目目录运行 `python -m scripts.prepare_acceptance --request <准备请求 JSON> --decision <人工决定 JSON>`。请求由 `request_document(directory, worktree_directory)` 生成，包含三个夹具文件的 SHA256、新评测目录和 code/test/review 工作树目录。人工决定必须为 `{"source":"human_chat","decision":"approve","request_sha256":"<request_digest(request)>"}`，且仅在用户明确批准基线提交和这三个工作树后由可信宿主记录。请求摘要采用排序、紧凑 JSON 的 SHA256；路径规范化或夹具变化后必须重新核对。该入口拒绝已有目标，不重放部分准备。

准备命令只复制明确列出的源码与测试，不复制夹具缓存；初始化独立评测仓库、一个基线提交和三个 detached worktree。它加载已有 deepseek-v4-flash/openai_chat 配置，但不构建模型、不检查或运行 Docker、不写费用账本。生成的 `host/binding.json` 保存真实会话 ID、基线、角色路径、待审批 Plan v1 及摘要；不会自动批准计划。worktree 创建后由宿主关联聊天。

`scripts.acceptance_binding.BoundAcceptance` 绑定持久化会话、`ChatRunner`、`TaskCommands` 与原始/恢复计量工厂。集成测试回调通过 `ExecutionGate` 单独提议和审批固定四项 Docker 测试，核对提交与不可变文件，在 SQLite 保存操作回执，并在宿主保存带候选身份的摘要。测试证据接受回调仅读取本会话关联的子任务数据库，通过核心 `restore_evidence` 校验参数、结果和快照哈希，再要求人工接受同一任务证据。缺失、漂移、回执不符或清理未确认均拒绝。回滚回调另核对所有文件恢复初始哈希及预期三项失败；已开始的验证阶段不能直接重复执行。

真实运行时必须由调用方提供人工审批适配器；准备入口的回调明确拒绝全部运行操作。准备成功只表示现场及验证接口绑定完成，不表示真实模型、中断恢复、集成或回滚已通过；新恢复尝试的结果也不能直接改写原批次为成功。
