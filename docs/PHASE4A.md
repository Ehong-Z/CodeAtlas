# 阶段4A：持久化核心

日期：2026-11-17（客户端日期）。范围依据总路线13.2与13.2.1：建立 SQLite 单一持久化源、五类记录和事务化操作状态，给阶段4B恢复提供证据。

## 如何启用

```powershell
python -m app.cli.codeatlas --workspace C:\work\sample --state-dir C:\work\agent-state --check
python -m app.cli.codeatlas --workspace C:\work\sample --state-dir C:\work\agent-state --read README.md
python -m app.cli.codeatlas --workspace C:\work\sample --state-dir C:\work\agent-state --patch C:\work\patch.json
```

`--state-dir` 显式启用持久化，目录必须在目标工作区外，数据库名为 `state.sqlite3`。未提供时沿用内存模式。检查配置不创建虚假任务；运行结果携带 Session 编号以便后续核对。非交互补丁/测试仍只预览并等待审批，不隐式批准。状态目录默认值、配置优先级和安装入口留待5B。

## 五类记录

| 记录 | 保存内容 |
| --- | --- |
| Session | Run/Session 标识、工作区、策略、状态、任务摘要 |
| Event | 会话内唯一递增序号、固定事件类型和受限元数据 |
| Checkpoint | 工作区、schema/策略版本、Git HEAD 与状态、文件哈希/大小/模式、目录、快照状态和预算 |
| Operation | 绑定、动作、目标快照、参数摘要和状态；不能作为可执行授权 |
| Receipt | 执行状态、结果摘要、退出码、清理确认等受限证据 |

任务、消息正文、参数、补丁、Diff、输出、任意模型 call ID 和未知工具名不直接落盘。自由文本只保存哈希/长度，已知类型、枚举与安全文件元数据由白名单投影。这个边界不是正则“隐藏看似密钥的字符串”。原始对话和可执行请求仍只在当前进程中。

检查点不默认扫描整个工作区；已有受限快照时记录实际清单，无快照时明确 `not_captured`。Git 只观察工作区根自身的安全 `.git` 元数据，不运行 Git 或仓库配置，不借用父目录仓库。补丁后重新捕获所选文件；捕获失败明确 `unavailable`，不会伪造写后哈希。

## 事务与故障行为

SQLite 使用 schema 版本、外键、FULL 同步及 `BEGIN IMMEDIATE`。一次操作转移中的 Operation、Event、Checkpoint 和可选 Receipt 共同提交或共同回滚，以 `expected_status` 作 CAS。终态不能覆盖，操作不能换绑会话、Run、工作区或策略。

执行中的操作转入终态必须带一致回执；未执行的拒绝可无回执。检查点和回执按关联事件的递增序号读回，不依赖可能重复或回退的墙钟时间与随机编号；操作保留已校验的原目标 SHA-256，便于对照检查点。

```text
proposed → 可信预览 → approved
  → 原子提交 executing + Event + Checkpoint
  → 补丁/隔离后端副作用
  → 原子提交终态 + Receipt + Event + 新 Checkpoint
```

| 故障位置 | 当前行为 |
| --- | --- |
| 提议、预览或确认写盘失败 | 停止并冻结入口，不能继续执行 |
| executing 提交失败 | 不调用补丁或执行后端 |
| 副作用后、回执提交失败 | 返回 `unknown/persistence_error`；磁盘保留 `executing`，不伪造成功回执 |
| 终态事务中途失败 | 回滚所有本次记录，不能留下半份回执或事件 |
| 写后快照不可用 | 保留真实回执，检查点标记 `unavailable` |
| Runtime 最终状态提交失败 | `failed/persistence_error`，`is_complete=false` |

状态目录禁止位于目标工作区内，检查已有路径组件、数据库和 SQLite sidecar，拒绝符号链接/junction、硬链接及异常文件类型。未知 schema 和损坏数据库报错，不自动重建覆盖。数据库故障错误封套不输出原始异常正文。

## 验证与限制

本轮全量 **266项：265通过、0失败、1跳过**，`compileall` 通过。新增65项包括持久化核心21项、Gate 8项、Runtime 9项、CLI 12项、真实进程中断矩阵1项和检查点14项。回归涵盖重开数据库、事务回滚与回滚失败、并发 CAS、终态回执保护、绑定核验、秘密哨兵不落盘、路径拒绝、安全 Git HEAD、执行前后断写、会话事件和非交互 CLI。

```powershell
python -m unittest discover -s tests -q
python -m compileall -q app tests
```

真实子进程分别在批准后、执行意图提交后、文件实际修改后但回执前、终态回执提交后调用 `os._exit`。重开数据库核对：前两者文件不变；中间两者按边界保留 `executing` 且无回执；已提交终态保留成功回执与实际修改。这验证持久证据边界，不等同于已经交付4B恢复命令，也不模拟断电或存储硬件故障。

真实 Docker 隔离验收仍需可信本地环境；未配置后端时继续禁止测试执行，不降级宿主。没有新增 Python 第三方依赖，没有安装 Docker 或拉取镜像。

阶段4A只建立持久证据，不提供 `resume` / `inspect`、自动重放、未知结果 reconciliation 或重启后的审批有效性。审批的单调时钟 TTL 不能跨进程复用；新进程不会从数据库生成批准能力。阶段4B还需完成应用前/后/回执前中断、工作树外部修改和审批过期矩阵，才能声称阶段4整体达到“不重复副作用的恢复”。

知识库记录：[CodeAtlas阶段4A实施记录](../data/docs/CodeAtlas阶段4A实施记录.md)。
