# 阶段3：受控编码闭环

实施日期：2026-11-16。依据：知识库根目录《CodeAtlas总设计与实施路线》第0.4节和第13.2节。

当前状态：阶段3代码、单元回归与 CLI 检查已完成；阶段2遗留的真实 Docker 隔离及真实后端端到端闭环验收仍待完成。当前执行后端未配置并返回 `unavailable`，不会退回宿主执行仓库代码。

## 本阶段交付

```text
读取当前源码及完整文件 SHA-256
  → propose_patch 提议已有文件修改
  → 可信入口显示 Diff，用户确认指定 operation_id
  → 基准复核，消费单次审批，受控写入与回执
  → run_tests 提议所选路径的定向测试
  → 另行预览、审批，在隔离副本中运行
  → 失败后在次数预算内提出新的修复补丁并复测
  → CompletionReport 核验变更、测试和当前快照
```

| 文件 | 责任 |
| --- | --- |
| `app/tools/patches.py` | 补丁参数、基准哈希、Diff、临时文件及替换写入 |
| `app/policy/authorization.py` | `phase3-v1` 策略和显式 `apply_patch` 能力 |
| `app/execution/gate.py` | 可信预览、复核、审批消费、串行执行、证据与变更摘要 |
| `app/tools/controlled.py` | 模型仅能提议补丁或测试；审批由可信宿主回调处理 |
| `app/tools/git_diff.py`、`git.py` | 受限 Git 观察，隔绝仓库可执行配置 |
| `app/execution/docker.py` | 固定标准库测试运行器、结构化测试计数与容器清理 |
| `app/harness/runner.py`、`spec.py`、`state.py` | 审批后继续、有限修复、预算与终态事件 |
| `app/harness/completion.py` | 基于外部执行证据的完成报告 |
| `app/cli/codeatlas.py` | `--patch`、`--git-diff` 与 `--verify-paths` |

## 补丁格式和保护

补丁是结构化完整内容替换，示例中的路径和占位符需要替换为真实值：

```json
{
  "changes": [
    {
      "path": "app/example.py",
      "base_sha256": "<当前原文件的64位小写SHA-256>",
      "content": "value = 2\n"
    }
  ]
}
```

`base_sha256` 必须对应当前完整文件字节。可使用 `read_file` 返回的 `sha256`，但只有 `sha256_scope == "full_file"` 才能作为补丁基准；截断读取的前缀哈希不能代替完整哈希。换行符也是哈希的一部分。

- 只修改已有 UTF-8 普通文件；不创建、删除、移动文件，不支持二进制或 NUL 内容。
- 拒绝敏感路径、越界、链接/junction、硬链接、内部缓存与备份路径；拒绝重复路径、未知字段和无变化项。
- 一份补丁最多16个文件，新内容合计64 KiB，预览 Diff 最多128 KiB。CLI JSON 与模型参数另受16000字节/字符的解析入口限制，实际可提交大小取更小的限制。
- 提议、确认及执行前复核基准。审批绑定身份、Run、工作区、参数、策略和快照；预览后用户修改目标文件，旧审批不能覆盖该修改。
- 同目录临时文件写入、刷盘，再逐文件 `os.replace`。单文件替换不代表多文件整体事务；已经尝试替换后发生异常，结果为 `unknown`，记录已改和已尝试路径，要求核对。
- 拒绝的相同提议不重复询问；已消费的失败、取消或未知操作不能重用审批。参数或基准变化需要新的提议与预览。未知写入不自动回滚或重放。

同一 Gate 在锁内完成复核、消费审批、副作用、回执和证据追加。Gate 只能声明一次 Run；重新创建注册表不能让另一个任务借用旧证据。上述保护适用于当前进程，不构成重启恢复或多进程事务。

## Diff 和有限修复

`git_diff` 分别标记暂存区与工作树 Diff，安全重命名显示删除和新增；未跟踪文件只列安全路径，不读取正文。没有独立 Git 仓库时返回 `unavailable`；Gate 仍可用本轮捕获的原字节和当前文件生成变更摘要。

Git 使用可信工作区外启动器、临时清洁 Git 配置和原对象存储；禁用 hooks、外部 Diff、textconv 和仓库 clean/process 配置，不改原索引。拒绝 `alternates` / `http-alternates`、链接和不支持的元数据。Diff 遇到敏感 tracked 或 HEAD 路径整体拒绝，避免重命名绕过过滤；所有索引、HEAD 和安全未跟踪路径合计最多200条，tracked 文件和 blob 单项最多1 MiB。输出、进程时间和取消另有预算。

`AgentSpec.max_repair_attempts` 默认2，允许0到10。一次已确认、清理完成且非零退出的失败测试进入修复状态；此后每次成功应用补丁都消耗一次修复次数，复测前连续补丁也计数。只有有效测试成功才能结束该状态，零测试或缺失计数不能重置预算。每份修复补丁和每次复测均重新审批，仍受模型回合与工具总次数限制。次数用尽返回 `repair_exhausted`；拒绝、结果未知或后端不可用会停止。

## 测试证据和完成报告

容器内子进程使用固定 `-I -S -B -c` 代码，先导入标准库 `unittest`，再加入快照工作目录并执行指定发现目录和模式。它输出唯一末行结构化测试计数；缺失、畸形、重复、非末行标记不能作为有效计数，零测试保留为0。工作区同名 `unittest.py` / `sitecustomize.py` 不能替换启动运行器；提前退出没有有效完成证据。

完成报告包括任务、净变更文件、Diff、每次测试请求/命令/后端/计数/退出码/清理状态/快照、修复次数、未验证项及风险。`is_complete` 要求：

1. 流程进入待完成核验状态：Runner 的模型正常停止，或 CLI 已处理完请求；没有取消、拒绝、预算耗尽或未知结果。
2. 有成功补丁和实际净变更，当前文件与已记录补丁结果一致。
3. 最新定向测试成功，`exit_code` 为整数0，`cleanup_confirmed is True`，`tests_run` 为严格正整数且无错误。
4. 后端身份与执行时一致，最新测试快照覆盖全部变更文件，并与当前所选工作区内容一致。

缺证据时保留 `unverified`，不会依据模型的“已完成”文字判定成功。`run_finished` 在生成报告后发出，与最终 Run 状态一致。测试替身会标明限制；测试计数和通过状态也不能证明恶意测试可信、完整覆盖或任意业务语义，`business_semantics_proven` 始终为 false。

## CLI 与退出码

从项目目录运行；补丁和测试是两次独立审批：

```powershell
python -m app.cli.codeatlas --check
python -m app.cli.codeatlas --git-diff
python -m app.cli.codeatlas --backend-check
python -m app.cli.codeatlas --patch patch.json --verify-paths app tests --test-start tests --test-pattern 'test*.py'
```

只有交互输入完整 `approve <operation_id>` 才执行对应操作。非交互只预览并退出3；审批仅在当前进程有效。补丁已批准后若测试被拒绝或不可用，已应用修改会保留，报告验证未完成。

| 退出码 | 补丁入口含义 |
| --- | --- |
| 0 | 完成报告通过 |
| 1 | 拒绝、取消、失败、结果未知，或补丁已应用但测试证据不足 |
| 2 | 配置、参数、基准、快照或审批冲突 |
| 3 | 等待可信本地交互确认，仅预览未执行该操作 |

隔离配置及资源限制沿用 [阶段2记录](PHASE2.md)。`--backend-check` 在当前未配置后端时返回 `unavailable`、退出1；`--check` 返回阶段3配置，测试执行保持禁用。

## 本轮验收与剩余边界

本轮全量共 **201项：200通过，0失败，1跳过**，`compileall` 通过。跳过项为真实 Docker 隔离验收；CLI 配置、非交互预览、批准/拒绝与缺少测试的未完成状态已验证。测试使用本机已有 Python 运行器，没有安装运行时或依赖。

```powershell
python -m unittest discover -s tests -q
python -m compileall -q app tests
```

回归包括用户修改冲突、审批拒绝与单次消费、部分写入未知、跨任务证据复用、执行串行化、连续修复与零测试预算、模块遮蔽及提前退出、Git 过滤器和外部对象路径。真实 Git 用例使用临时仓库；测试替身与受控子进程用例不等同于真实 Docker 验收。

仍需用户准备可信本地 Docker 和不可变镜像后，运行 `tests/test_docker_isolation.py`，再在真实后端完成补丁审批→测试审批→完成报告的端到端验收。本轮不安装 Docker、不拉镜像、不提交项目 Git、不删除知识库数据；阶段4持久化、Checkpoint 和重启恢复尚未实施，未知副作用不能在重启后自动重放。

知识库说明见 [CodeAtlas阶段3实施记录](../data/docs/CodeAtlas阶段3实施记录.md)。
