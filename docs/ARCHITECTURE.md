# CodeAtlas 架构

CLI与阶段6C独立Web入口共享受控运行时、SQLite和执行门禁。Web服务仅绑定127.0.0.1，通过HTTP命令与SSE事件连接React/Vite页面；CLI和核心模块不反向依赖Web。

```text
React/Vite → 本机HTTP/SSE → TaskManager → ChatRunner / ChatConversation
                                   ↓                    ↓
                            SQLiteStore ← 持久事件与脱敏消息
                                                        ↓
                                   ChatToolRegistry → ExecutionGate
```

受控注册表继续接通补丁、测试与完成检查：

```text
CLI → ReadOnlyToolRegistry → Filesystem/Search/Git/Rules
 ↓
Harness Runner → Model Adapter → 规范化 RunState → EventRecorder/Session
 ↓
ControlledToolRegistry → propose_patch / run_tests → 可信审批回调或暂停
 ↓
可信本地入口 → 预览 → 明确确认 → ExecutionGate → ExecutionBackend
                              ↓                 ↓
                       快照复核与单次审批     受控补丁 / Docker 临时副本
                                                       ↓
                                         证据历史 → 有限修复 → CompletionReport
```

模型只产生规范化文本或工具调用提议；宿主负责校验、预算、状态、路径策略和事件。模型工具入口没有批准、执行和 Shell 能力；没有可信审批回调或回调返回待定时，Runner 暂停并补齐批次结果。`stop` 只表示模型回合结束；只有完成报告核验成功，Run 才变为 `completed`。阶段4A允许注入同一个 SQLiteStore，CLI 由 `--state-dir` 启用；阶段4B已提供 `inspect`、`resume` 和 `reconcile` 恢复核对入口。

## 边界

- `workspace_root`、Session/Artifact 目录和安装目录分开管理。
- 原始模型消息与运行摘要分开保存；日志只输出事件元数据。
- 模型配置通过依赖注入传入，测试默认使用假模型，不产生付费请求。
- `AGENTS.md` 作为不可信项目数据加载，不能改变宿主策略；`.env`、`.git`、凭据、私钥和重解析点默认拒绝。
- Registry 对完整工具结果执行序列化输出上限；Runner 累计工具与答案正文用量，超限用小型结构化错误封套结束派发。
- Runner 取消回调在执行期间与 Registry 原回调合并，退出时恢复；Git 进程有捕获上限和运行中取消/截止时间。
- `AuthorizationContext` 绑定身份、Run、工作区、策略版本和能力；仅结构化 `run_tests` 与有明确能力的 `apply_patch` 可以进入执行审批。
- 审批绑定当前会话、操作编号、规范化参数、后端配置和快照；成功预览后才能确认。确认及执行前重新捕获快照，变动即拒绝；审批有 TTL，执行前原子消费，终态或未知结果不可重放。
- Gate 在同一锁内核验、消费审批、执行副作用、写回执和追加证据；一个 Gate 只能绑定一次 Run，重新包装注册表不能借用旧任务证据。
- 补丁必须携带每个原文件的 SHA-256，只修改已有 UTF-8 普通文件，不创建、删除或移动文件；最多16个文件、内容64 KiB、Diff 128 KiB。每个目标先写同目录临时文件，再 `os.replace`；多文件写入不是整体事务，部分结果未知时停止并要求核对，不回滚覆盖用户修改，不自动重放。
- Git 状态与 Diff 使用可信启动器和临时清洁 Git 配置，阻止仓库 clean/process、外部 Diff 等配置触发宿主命令；Diff 逐路径有界读取，暂存区与工作树分开标记。Diff 遇敏感 tracked/HEAD 路径整体拒绝，未跟踪文件只列安全路径；拒绝外部对象替代目录、链接与不支持的索引模式，所有索引、HEAD 和安全未跟踪路径合计最多200条，tracked 文件及 blob 单项最多1 MiB。
- 快照限制文件数、字节、扫描、深度和清单大小，拒绝敏感路径、链接与特殊文件；归档只使用捕获的字节，不在容器启动时重读宿主源码。
- Docker 使用可信本地不可变镜像和可信工作区外启动器；不继承宿主 Docker context、凭据和代理配置。无宿主挂载，默认断网、非 root、只读根目录、临时文件系统和资源限制。
- 后端未通过检查就禁用执行。容器清理独立于取消信号；清理不确定返回 `unknown`，不能把测试退出等同于容器已清理。
- 测试子进程使用固定 `-I -S -B -c` 运行器，先导入标准库 `unittest` 再加载快照路径；只有合法的唯一末行结果标记才记录测试计数。零测试、缺失计数、提前退出或旧测试快照不能满足完成条件；计数不能证明恶意测试可信或业务语义正确。
- 失败后的每次成功补丁均计入修复次数，直到有效复测成功；零测试或缺失计数不能重置修复状态。默认最多2次，允许0到10次，整体仍受模型和工具预算限制。审批拒绝、未知结果及后端不可用立即停止。
- `CompletionReport` 核验成功补丁、净变更、最新测试的零退出码/正整数计数/清理状态、后端身份、测试快照覆盖全部变更以及当前工作区一致性；缺证据列入 `unverified`，不以模型文本判定完成。
- SQLiteStore 是启用持久化时唯一的磁盘记录源；Session、事件、检查点、操作与回执共用数据库，不另写 JSONL。审计事件经过受限元数据投影；聊天消息经脱敏、有界保存以便恢复。Web强制启用持久化，实时完整事件仅有界缓存在内存，重启后展示审计摘要。
- 操作状态变更、事件、检查点和可选回执在 `BEGIN IMMEDIATE` 事务内提交，以期望状态 CAS 阻止并发消费和终态覆盖。已提交的 `executing` 必须先于补丁或后端调用；终态提交失败保持磁盘 `executing`，本轮返回 `unknown` 并冻结 Gate。
- 检查点保存工作区、schema/策略版本、根仓库安全 HEAD、快照状态、文件实际哈希/大小/模式、目录及受限预算。补丁执行后重新捕获所选路径；失败时写 `unavailable`，不把旧快照称为当前状态。
- 状态目录必须位于目标工作区外；拒绝链接、重解析点、硬链接数据库及异常 sidecar。数据库使用 FULL 同步、外键和 schema 版本核验。
- Runner 和 Session 先持久化再追加成功事件；最终 Session 与检查点提交失败时不报告完成。磁盘 Operation 只是证据，不能还原内存中的批准能力；跨进程恢复须重新核对工作区快照，旧审批失效，未知结果通过关联操作核对且不重放副作用。
- 旧数据目录保留但不作为编码工作区，也不在阶段0自动删除。

Web变更请求要求精确Host、本机Origin与CSRF；审批绑定operation_id和目标快照，审批审计成功后才向等待线程发布决定。取消和关闭先设置取消标记，持久化失败不会恢复执行；重启使待审批失效，恢复与未知操作核对不重放副作用。同一工作区只运行一个Web服务实例，并避免CLI同时写入。

阶段6C全量484项测试通过，包含8项真实Docker；浏览器逐项批准后的真实容器测试、15项探针及清理确认通过。真实模型烟测仍待完成。当前操作与验收见 [阶段6C](PHASE6C.md) 和 [6C进度记录](PHASE6C_PROGRESS.md)，补丁格式见 [阶段3](PHASE3.md)，持久化与恢复见 [阶段4A](PHASE4A.md) 和 [阶段4B](PHASE4B.md)。
