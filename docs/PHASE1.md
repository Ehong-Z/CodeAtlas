# 阶段1：只读 Harness

执行日期：2026-11-15。依据：知识库根目录《CodeAtlas总设计与实施路线》第0.4节、第7章和第13.2节。

## 交付范围

阶段1在阶段0同步 Runner 上加入受授权工作区约束的只读能力：

- 工作区路径规范化，拒绝越界、绝对路径、Windows ADS/设备路径、敏感文件和符号链接/junction 重解析点。
- `list_files`：有限条目扫描，跳过 `.git`、缓存和 `.codeatlas` 等内部目录。
- `read_file`：有界 UTF-8 流式读取、行号、二进制拒绝、取消/超时和 SHA-256 读取范围证据。
- `search_text`：字面文本搜索，限制文件数、总字节、匹配数、输出字符和时间预算；跳过敏感、二进制、缓存和重解析点。
- `git_status`：固定工作树和 `.git` 元数据目录，最多捕获 64 KiB，超量停止进程；支持运行中取消和截止时间。非 Git 工作区结构化返回 `unavailable`，不向父目录自动扩大授权范围。
- `AGENTS.md` 规则发现：按工作区根到目标目录顺序返回作用域、SHA-256 和有界内容；规则标记为不可信数据，不改变权限。
- 内存 `SessionRecord`：保存任务摘要、消息/事件摘要、预算、取消状态和 `session_id`；不提供阶段4重启恢复。
- `ReadOnlyToolRegistry`：统一 schema、参数校验、只读路由、工具事件、取消和超时结果；所有工具结果按序列化 JSON 长度限制输出。
- Runner 把宿主取消传给运行中的工具，在模型返回和每次派发前检查取消；批次停止后仍补齐已接受工具调用的结果配对。

## CLI

```powershell
python -m app.cli.codeatlas --check --workspace <目录>
python -m app.cli.codeatlas --list . --workspace <目录>
python -m app.cli.codeatlas --read README.md --workspace <目录>
python -m app.cli.codeatlas --search "needle" --path src --workspace <目录>
python -m app.cli.codeatlas --git-status --workspace <目录>
python -m app.cli.codeatlas --rules src --workspace <目录>
```

命令只读取工作区或观察 Git；没有补丁、写文件、测试、Shell、安装依赖、网络和真实模型请求。`--demo` 仍返回 `status=incomplete`，不能把 `stop` 当成任务完成。

## 安全边界

路径策略在解析前检查每个组件，并在解析后核对工作区包含关系。默认拒绝 `.env*`、`.git` 内容、凭据、私钥、SSH/AWS 配置、`.codeatlas` 和迁移备份。搜索和读取都有限制内存/输出；项目规则只进入上下文，不能授权写入或执行。

Git 观察使用固定参数、无 Shell、禁用可选锁和 fsmonitor。使用 NUL 分隔解析路径，重命名的来源和目标都过滤敏感路径；空格、引号和换行文件名不会绕过过滤，截断时丢弃不完整记录。

Registry 的 `max_output_chars` 限制单次工具结果；Runner 的同名预算由工具结果和最终答案共同消耗。显式 `max_bytes` 不能绕过限制，超量返回结构化 `output_budget_exhausted` 并停止后续派发。小型错误控制封套不计入正文预算，保证极小预算下仍能报告错误且不产生破损 JSON。

Session 是内存组件；CLI 将工具事件写入 Session，Runner 使用运行事件记录器。当前没有跨进程保存或恢复。阶段1不把独立目录、`cwd` 或 Git worktree 当作强制沙箱；测试/构建/命令执行继续禁用。

## 验收

```powershell
python -m unittest discover -s tests -v
```

本阶段共 **67 项测试通过，0 失败、0 跳过**，覆盖路径越界与重解析点、敏感文件、规则层级、只读文件/搜索预算、非 Git 工作区、Git 有界进程与取消、真实 Git 仓库、Session 脱敏、统一输出预算、Runner 工具配对和 CLI。

`python -m compileall -q app tests` 通过；`--check`、`--list`、`--read`、`--search`、`--rules` 和临时真实 Git 仓库状态观察通过。主项目目前没有 `.git`，因此 `--git-status` 正常返回 `unavailable`；真实 Git 验证使用临时仓库，不改变项目版本历史。

## 未交付

阶段2的 Policy/Approval 执行后端和强制隔离、阶段3的补丁/Diff/定向测试/有限修复、阶段4的持久化恢复、真实模型和任意命令执行均未实现。审批模块仍是独立语义组件，尚未接入真实副作用执行链。
