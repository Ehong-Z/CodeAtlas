# 阶段4B：恢复与核对

日期：2026-11-17。阶段4B在阶段4A的 SQLite 证据之上提供 `inspect`、`resume` 与 `reconcile`，恢复流程只核对当前工作区和持久化记录，不重建审批能力，也不调用执行后端。

## 命令

```powershell
python -m app.cli.codeatlas --workspace C:\work\sample --state-dir C:\work\agent-state --inspect SESSION_ID
python -m app.cli.codeatlas --workspace C:\work\sample --state-dir C:\work\agent-state --resume SESSION_ID
python -m app.cli.codeatlas --workspace C:\work\sample --state-dir C:\work\agent-state --reconcile SESSION_ID OPERATION_ID
```

`--inspect` 返回 Session、Event、Checkpoint、Operation 和 Receipt 的受限投影。每个捕获检查点同时保存原始 `selected_paths`，恢复时按同一选择范围重新捕获；因此目录新增文件会被发现，显式文件选择不会扫描同级未选文件，旧检查点缺少选择范围时只返回 `unavailable`。`--resume` 先重新捕获当前快照，再处理未完成操作：`proposed`/`approved` 统一取消，避免过期审批跨进程继续；`executing` 且没有终态回执的操作封存为 `unknown`，要求后续核对。终态操作只报告证据，绝不重复副作用。`--reconcile` 只允许记录保守的 `unknown` 核对结果，不接受参数、补丁或执行授权。

所有恢复命令必须显式提供工作区外的 `--state-dir`。退出码 `0` 表示完成读取且没有冲突或未知结果，`1` 表示存在工作区冲突或 `unknown` 需要人工核对，`2` 表示参数或持久化错误；缺少状态目录返回 `state_dir_required`。成功恢复只封存历史证据，不代表原编码任务已完成。

## 恢复矩阵

| 中断位置 | 重启后的动作 | 是否重放 |
| --- | --- | --- |
| 应用前，操作仍 `approved` | 重新捕获目标快照并取消旧审批 | 否 |
| 应用前，工作树已被外部修改 | 记录取消/冲突证据，要求重新提议 | 否 |
| 应用后、回执前，操作为 `executing` | 标记 `unknown`，保存当前快照并要求核对 | 否 |
| 回执已提交，操作为终态 | 只读返回成功/失败/取消/未知证据 | 否 |
| 审批 TTL 已过期 | 新进程不恢复 ApprovalSession，旧操作失效 | 否 |

恢复前的当前快照是新的证据；数据库中的旧快照只用于比较，不能直接当作当前授权。工作树或 Git HEAD 变化返回 `conflict`；Git 证据不可用或目标已删除返回 `unavailable`，不会宣称工作区未变化。未知结果不自动判断补丁是否需要再次应用，也不调用 `ExecutionGate.execute`。这样即使副作用已经发生，也不会因重启而盲目重复。

## 验证

新增 `tests/test_recovery.py`，覆盖摘要检查、审批失效、无回执执行、外部修改、目录新增、嵌套文件选择、空目录、Git HEAD 变化、删除目标、旧检查点、终态不重放和未知核对。新增 `tests/test_phase4b_cli.py` 的5项回归，覆盖只读摘要检查、恢复失效、不重放、必须显式状态目录和能力声明；阶段4B及持久化相关定向回归共65项通过，`compileall` 通过。完整套件为288项：286项通过、1项跳过（真实 Docker 未配置）、1项因 Python 3.14 Windows 下 `app/execution/process.py` 关闭阻塞 stdin 时的既有 `OSError: [Errno 22] Invalid argument` 失败；该错误与阶段4B改动无关。阶段4A CLI 检查更新为 `stage: 4B`、`recovery_supported: true` 与 `recovery_replays_side_effects: false`。真实 Docker 隔离验收仍需可信本地后端，阶段4B不改变该限制。
