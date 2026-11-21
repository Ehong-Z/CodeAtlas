# 代码导览

当前主线是本地 CodeAtlas：

- `app/runtime/`：消息结构、严格校验和可注入模型适配器。
- `app/harness/`：任务状态、Session、预算、事件、有限修复与唯一同步循环。
- `app/harness/completion.py`：用变更、最新测试与当前快照构建可信完成报告。
- `app/harness/persistence.py`：唯一 SQLite 存储、五类记录、严格摘要投影、事务与操作 CAS。
- `app/harness/recovery.py`：重启后的证据检查、当前快照重捕获、过期审批失效与未知结果封存；不重建审批、不调用执行后端。
- `app/harness/checkpoint.py`：工作区、策略版本、安全 Git HEAD、实际快照哈希与预算检查点。
- `app/core/config.py`：模型预算、CLI/TOML/环境变量配置合并、来源记录和持久化选择。
- `app/core/paths.py`：项目根、工作区解析、平台配置路径和按工作区哈希隔离的默认状态目录。
- `app/tools/`：文件读取、搜索、Git 观察、规则发现，以及只能提议补丁或测试的 `ControlledToolRegistry`。
- `app/tools/patches.py`：基准 SHA-256、已有 UTF-8 文件、Diff 预览和有界替换写入。
- `app/tools/git_diff.py`：清洁 Git 配置、元数据核验、暂存区与工作树 Diff，未跟踪文件只列路径。
- `app/policy/`：工作区路径、冻结授权上下文、参数策略与单次审批状态机。
- `app/execution/snapshot.py`：有限文件捕获、确定性清单和只含捕获字节的归档。
- `app/execution/gate.py`：提议、预览、确认、快照复核、单次审批、执行意图先提交、原子终态回执及故障冻结。
- `app/execution/backend.py`、`docker.py`：执行后端接口、不可用后端与受限制的 Linux Docker 后端。
- `app/execution/process.py`：有限 stdin/stdout、超时、取消和进程回收。
- `app/cli/codeatlas.py`：唯一主入口，提供 `codeatlas` / `python -m app.cli.codeatlas`、只读命令、假模型演示、`--backend-check`、交互审批测试、`--patch` / `--verify-paths` 及 `--inspect` / `--resume` / `--reconcile`；5A封套分别标识恢复命令，5B从 `load_cli_settings` 接入配置与状态目录，5C在 TTY 中把事件摘要交给 stderr 渲染器。
- `app/cli/contract.py`：阶段5A稳定 JSONL 封套、事件序号、状态归一化和退出码映射。
- `app/cli/progress.py`：阶段5C统一交互渲染器；仅消费既有 CLI 事件，在 TTY 的 stderr 展示审批、进度、Diff 摘要和错误上下文，非 TTY 保持安静。
- `pyproject.toml`：最小标准库运行依赖、setuptools 构建元数据和 `codeatlas` 控制台入口。
- `tests/`：阶段0至5C的纯标准库测试；真实 Docker 隔离测试需要显式配置可信镜像。
- `docs/PHASE4A.md`、`docs/PHASE5C.md`、`data/docs/CodeAtlas阶段4A实施记录.md`、`data/docs/CodeAtlas阶段5C实施记录.md`：持久化、交互和知识库记录；前阶段记录继续保留。

阶段4A通过显式 `--state-dir` 接通持久化核心，阶段4B已提供保守恢复与核对命令，阶段5A冻结 CLI 契约，阶段5B增加可安装入口、配置优先级和按工作区哈希隔离状态目录，阶段5C增加只读事件渲染和跨目录交互体验；真实 Docker 隔离验收仍待完成。旧 Wiki、RAG、网页、个人助手和项目对比代码不属于当前主线。
