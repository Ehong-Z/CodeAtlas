# 阶段5C：交互产品化与跨目录体验

日期：2026-11-17。

阶段5C建立在阶段5A冻结的 `codeatlas-cli/v1` JSONL 契约和阶段5B安装/配置能力之上。目标是让人工使用 TTY 时能看到真实的审批、操作、Diff 和错误上下文，同时保持脚本、CI 和管道使用时的机器输出稳定。

## 交互边界

- stdout 继续只输出 JSONL 事件，不插入颜色、进度条或自然语言提示。
- 当 stdout/stderr 都是 TTY 时，统一渲染器把人类可读摘要写到 stderr；它不改变事件内容、顺序、退出码或审批状态。
- 非 TTY（管道、重定向、CI）不输出装饰性 stderr 文本，调用方只消费原有 JSONL。
- `--non-interactive` 在参数解析失败时也关闭渲染；stdin、stdout 或 stderr 任一不是 TTY 时均不读取审批输入。
- 渲染器只消费 `approval_preview`、`operation_result` 和终态 `result`；不直接调用工具、策略、审批或执行后端。
- 任何写入或隔离测试仍必须通过 Policy、Approval 和 ExecutionGate，TTY 层不能隐式批准。

## 展示内容

TTY 摘要按事件类型展示：

| 事件 | 展示重点 |
| --- | --- |
| `approval_preview` | 操作类型、`operation_id`、目标工作区、绝对配置/状态路径和有界 Diff；CLI 另外显示审批命令 |
| `operation_result` | 操作结果、变更文件数量、Diff 统计；事件提供时显示测试退出码、数量和清理状态 |
| `result` | 规范化 outcome、退出码、错误码、完成判定、未验证项和会话编号；事件需要核对或等待审批时提示下一步 |

路径展示使用规范化绝对路径，便于从任意 cwd 启动后定位 workspace、config 和 state。Diff 只展示事件中已经生成的摘要，不在交互层重新读取或修改工作树。

## 错误和退出码

交互提示必须与 JSONL 中的 `outcome`、`error.code` 和 `cli_exit_code` 一致。错误提示包含可行动的上下文（例如审批等待、后端不可用、路径冲突、预算耗尽或需要恢复），不隐藏原始证据。阶段5A退出码保持不变：0 完成，1 未完成/运行停止，2 参数、配置或持久化错误，3 等待审批。

## 跨目录验收

从与源码不同的 cwd 调用已安装的 `codeatlas`，显式传入 `--workspace`，应同时满足：

1. stdout 每行仍是合法 `codeatlas-cli/v1` JSON。
2. stderr 仅在 TTY 下出现人类可读摘要。
3. `workspace`、`configuration_file`、`state_database` 和默认状态目录为正确绝对路径。
4. 相同 workspace 在不同 cwd 解析到同一哈希状态目录；不同 workspace 不共享状态。
5. 非交互模式不隐式批准补丁或测试，退出码和 JSONL 终态保持 5A 语义。

## 验收记录

阶段5C应至少运行：

```powershell
python -m unittest tests.test_phase5c_cli tests.test_phase5c_progress -v
python -m unittest discover -s tests -v
python -m compileall -q app tests
python -m pip wheel --no-deps --no-build-isolation . --wheel-dir .tmp-wheel
```

专项测试覆盖 TTY stderr、非 TTY 安静输出、混合 TTY 审批、非交互参数错误、Diff/错误/完成摘要、绝对路径和跨 cwd console-script 回归；本轮阶段5C专项共21项通过，wheel 安装后跨两个 cwd 的 console-script 烟测通过，`compileall` 和 wheel 构建通过。最终全量回归运行341项，340项通过、1项真实 Docker 隔离测试跳过。真实 Docker 隔离测试仍需可信本地镜像，跳过不构成容器闭环验收结论。

验证期间，既有 `test_git.GitToolTests.test_repository_clean_and_process_filters_are_not_executed` 曾出现间歇性失败；两次单项复跑和最终全量复跑均通过。该 Git 测试的稳定性问题保留记录，本阶段未修改 Git 工具或该测试。

## 安全不变量

交互层没有新的文件写入、网络请求、模型调用或审批来源。它只能格式化已经由 CLI contract 产生的事件，因此不会绕过路径策略、授权上下文、单次审批、快照复核、执行隔离和完成报告。
