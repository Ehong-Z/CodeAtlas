# Evidence — 搜索目录队列优化（Tier 2）

状态：隔离树最终验证通过；回填情况见文末。

## 合同与授权

- 规格：本目录 `SPEC.md`。
- 用户批准原话：“可以 开始”。
- 隔离快照：`674e3f01de2de5bc1796feb93ce7406d43a9fb5d`。
- 待验源码：`aec55bd`。最终报告生成后补全完整 SHA。
- 仅使用项目现有环境；无新增依赖。Python、Ruff、mypy、coverage 版本由入口记录。
- 重跑入口：在项目根执行 `python scripts/verify_search_queue.py --report-dir <项目外全新绝对目录>`。
- 验证入口依赖此仓库中的快照提交来计算任务差异；迁移到不含该提交的独立仓库时不可直接声称已重现。

## 规格与检查映射

| 合同 | 检查 | 最终状态 |
| --- | --- | --- |
| 广度优先扫描与结果顺序 | tests.test_search.SearchToolTests.test_search_preserves_breadth_first_directory_order | 通过 |
| 文件预算与截断结果 | tests.test_search.SearchToolTests.test_search_file_budget_preserves_breadth_first_result | 通过 |
| 现有匹配、行列、预算、编码、取消、超时、链接与敏感文件规则 | tests.test_search.SearchToolTests 现有五项测试 | 通过 |
| 注册表、CLI 兼容 | 全量测试及真实 CLI 临时工作区搜索 | 通过 |
| 不改签名、返回结构、默认预算及安全分支 | 全量测试及隔离快照差异审查 | 通过；不构成全输入等价证明 |
| 不增加依赖、配置、业务功能 | 任务文件差异审查 | 通过；仅新增验证脚本和证据文档 |
| 不覆盖既有修改及暂存区 | 回填前源文件 SHA-256 与 index SHA-256 核对 | 通过；原 index 未变、其余快照文件未变 |
| 减少队列搬移 | 多档宽度 FIFO 微基准，5 次中位数 | 通过；无耗时阈值 |

## 历史发现与修正

1. 沙盒基线因固定用户锁目录访问失败；改为已获批准的沙盒外执行，没有替换或削弱锁实现。
2. 手工 Git worktree 无法在桌面附件注册：桌面用户与沙盒用户所有权不同。所有后续操作显式使用绝对路径和单命令 safe.directory 参数，没有改全局配置。
3. 初版测试夹具将 scandir 替换为仅支持上下文管理的对象，导致两项 TypeError。修正为可迭代边界替身；未修改生产实现来迎合夹具。
4. 首次 LIFO 变异存活：该目录布局的结果顺序恰好相同。增加真实目录访问顺序断言后，两项新测试均明确因 AssertionError 检出变异。
5. 初始隔离基线 884 项，1 项失败、8 项跳过。原因是叠加删除文件后残留空的 app/harness 等旧目录，源工作区没有这些目录。仅清理已核对位于隔离根、源项目不存在的空目录；架构测试五项随后通过。没有修业务代码或放宽测试。
6. 第一次最终运行全量 886 项通过、8 项跳过，但验证入口随后读取 Git 中文输出时使用系统 GBK 解码失败。脚本显式 UTF-8 后重新启动完整最终运行；不把前次结果冒充最终结果。

## 已知边界

- Docker 隔离验收依赖可信镜像与 Docker，本环境未配置；严格保留项目原有八项允许跳过的规则。
- 属性测试框架未新增：本改动只替换内部 FIFO 容器，使用确定性目录结构与预算测试，未验证任意生成的文件系统。
- 手工变异替代自动 AST 变异工具，只验证指定三类错误；独立副本拒绝链接、禁用字节码，核对导入路径、源码 SHA、测试数及具体 AssertionError。
- 队列微基准不代表磁盘搜索端到端加速比例。
- 独立代理验证：not performed。
- 隔离树不包含原项目忽略的环境文件、构建物或运行状态；借用原 Python 环境，未进行干净环境重装。
- 原项目既有未提交改动作为基线保存于隔离快照，未在原树暂存或提交。

## 最终新鲜运行

入口实际命令（在隔离项目根执行）：

```powershell
& 'D:\Files\zou\CodeAtlas\.venv\Scripts\python.exe' scripts\verify_search_queue.py --report-dir D:\Files\zou\CodeAtlas-optimization-evidence-20261128\final2
```

退出码 0。Python 3.14.10；coverage 7.17.3；Ruff 0.17.6；mypy 2.4.1。开发工具固定版本见 `requirements/dev.txt`。入口逐条命令及输出保存在项目外 `final2/` 目录；聚合结果为 `final2/final.json`。

| 层 | 入口执行的命令或检查 | 实际结果 |
| --- | --- | --- |
| 全量测试 | `python -m coverage run --branch scripts/quality_gate.py --report <外部路径>/quality.json` | 886 项运行，878 通过，0 失败、0 错误，8 项已知 Docker 跳过；最终运行 279.528 秒 |
| 编译 | `python -Werror -m compileall -q app scripts tests` | 退出码 0 |
| Lint | `python -m ruff check app scripts tests` | All checks passed，退出码 0 |
| 类型 | `python -m mypy app` | 88 个源码文件无问题，退出码 0 |
| 实现变更行覆盖 | `python -m coverage json --data-file <外部路径>/coverage.data -o <外部路径>/coverage.json`，随后 `changed_coverage` | 3/3：search.py 第 3、40、46 行；缺失会非零退出 |
| 检查器负控 | 将 executed_lines 清空，再调用同一门禁 | 拒绝，消息 `Changed lines not covered: [3, 40, 46]` |
| 负控自身检查 | 用无条件放行的替身替换覆盖检查器 | 负控拒绝，消息 `Coverage checker accepted missing changed lines` |
| 手工变异 | 三个临时源码副本，分别运行具名 unittest；各命令见 mutant-*.log | 3/3 检出；LIFO 两项断言失败，预算与目录跳过各一项断言失败；0 导入错误、0 跳过 |
| 乱序全量 | `python scripts/verify_search_queue.py --shuffle-seed 20261128` | 886 项，878 通过，0 失败、0 错误，8 项已知跳过；268.111 秒 |
| 真实 CLI | `python -m app.cli.codeatlas --workspace <临时目录> --search needle` | 退出码 0；hit.txt 第 1 行第 1 列命中 needle |
| 复杂度与能力差异 | 审查相对于隔离快照的任务差异 | 生产实现新增 deque 导入、替换初始化与出队；无新增生产分支、文件/网络/子进程能力 |
| 凭据与依赖 | 审查任务差异和依赖文件 | 未发现凭据字面量；依赖未变；此为人工差异审查，不等同专用凭据扫描器 |

队列微基准为相同 FIFO 出队操作，5 次中位数，单位毫秒：

| 队列宽度 | list | deque |
| --- | --- | --- |
| 1,000 | 0.1099 | 0.0498 |
| 10,000 | 6.1058 | 0.3223 |
| 50,000 | 150.5719 | 1.5938 |

这些结果只说明队列操作的测量结果，不能代表文件搜索的整体加速比例。

## 未执行或替代的层

- N-A：依赖漏洞和许可证审计，本任务未改变依赖集合。
- N-A：独立格式检查，项目未配置或执行独立格式门禁；保留既有风格并执行 Ruff。未声称全项目已格式化。
- SUBSTITUTED：自动 AST 变异工具未安装，按批准规格使用三项手工变异；不能覆盖未枚举的变异。
- 未执行：泛化属性测试、Docker 真隔离、其他 Python/操作系统矩阵、外部模型联网测试、独立代理验证。
- 结构盲点：同一作者编写测试、实现和验证脚本，用户批准 SPEC 有助于限定范围，仍不构成绝对正确性证明。负控只证明已知缺失覆盖能触发失败。

## 回填记录

回填采用修改前逐文件 SHA-256 和原 index 哈希校验；不做原项目提交。实际回填后验证结果保存在项目外 `landing.json`、`landing-search.log`。

回填完成：5 个任务文件与已验隔离树逐字节相同；原暂存区哈希未变，其余快照文件未变。回填后搜索测试 7 项通过、0 跳过。原树未提交。
