# 阶段0：核心抽取与清理

执行日期：2026-11-15。依据：知识库根目录《CodeAtlas总设计与实施路线》第零章与第13.2节。

## 基线与范围

本项目没有 Git 仓库。迁移前生成源码与工程文件 ZIP、逐文件 SHA-256 清单，存放在项目内 `.migration-backups/`。快照包含原 `app/`、`scripts/`、`tests/`、`requirements/`、`deployment/`、`docs/` 和根工程说明；不包含 `.env`、`.env.example`、数据、凭据或私人数据库。不能把它称作完整项目备份。

原默认依赖由 `requirements.txt` → `requirements/web.txt` → `workflow.txt` → `rag.txt` → `base.txt` 引入。原 `tests/test_architecture.py` 的六项测试验证旧 HTTP、对比、索引和 Compose。当前 Python 3.12.14 环境未安装 FastAPI，旧测试在导入阶段失败；未重新安装旧业务依赖，也未请求聊天或 Embedding 服务。

## 精确迁移清单

删除文件的逐项清单及原始哈希保存在 `phase0-manifest.json`，与迁移快照同目录。清理仅作用于下列精确路径中的源码和工程文件；新实现先独立通过测试，再执行删除。

| 范围 | 处理 |
| --- | --- |
| `app/api/`、`app/web/`、`app/projects/`、`app/retrieval/` | 删除旧 Wiki、网页、对比、索引检索代码 |
| `app/personal/` | 删除个人助手代码；审批语义提取为独立机制，不读取或删除私人数据库 |
| `app/agents/` | 消息协议和有限循环迁入 `runtime/`、`harness/` 后删除旧业务 |
| `app/cli/dashboard.py`、`menu.py`、`personal.py`、`workflow.py` | 删除旧启动器；新主入口为 `app.cli.codeatlas` |
| `app/core/chunking.py`、`citations.py`、`documents.py`、`embeddings.py`、`github.py`、`llm.py`、`qa.py`、`sources.py` | 删除旧 RAG 专用实现 |
| `app/core/config.py`、`paths.py`、`observability.py`、`context.py` | 通用约束改写为编码配置、工作区路径、运行摘要和上下文预算 |
| `scripts/`、`deployment/`、`.dockerignore` | 删除旧构建/导入/索引/部署脚本和容器入口；后续代码执行隔离另行实现 |
| `requirements/rag.txt`、`web.txt`、`workflow.txt` | 删除旧依赖层；默认入口仅保留新主线所需项 |
| `tests/test_architecture.py`、README、CODEMAP、工程说明、`.env.example` | 替换为编码主线契约，不保留旧业务通过记录作为新能力证明 |

完整保留 `data/`、`.env`、`.vscode/`、知识库根目录其他文件、练习项目、历史基线及既有文档备份。旧数据在后续编码主线验证后另行逐项核验，本阶段无数据删除。

## 实施决定

- 阶段0以标准库同步 Runner 提取唯一循环，不保留未被新核心使用的 LangGraph 和其他第三方依赖。模型接口保持可替换，后续若确有流程编排需求再评估。
- 默认入口只做环境检查；显式假模型演示用于验证协议，不能被标记为完成真实编码任务。
- 阶段0没有源码读取/搜索工具、文件写入、Shell 或测试执行后端。模型返回 `stop` 只产生待验收结果；真实任务仍报告未完成。
- 审批提取仅提供内存中的提议、成功预览、确认、取消、参数/目标指纹约束；没有文件执行器，也没有跨进程授权继承。
- 审批、上下文字符预算和严格参数解码都是独立原语，尚未接入 Runner 的实际执行链；它们不能被描述为已完成的工具执行能力。

## 验收记录

- 基线快照：`.migration-backups/phase0-20261116/pre-phase0.zip`。
- 基线清单：`.migration-backups/phase0-20261116/phase0-manifest.json`。
- 快照核验：84个清单条目全部存在于 ZIP，SHA-256 不匹配数为0；清单标记不包含数据、环境文件和 Git 仓库。
- `python -m unittest discover -s tests -v`：21项通过（审批、架构、CLI、配置、协议和 Harness 相关测试）。
- `python -m app.cli.codeatlas --check`：返回 `status=ok`，未配置模型，工具和执行均禁用。
- `python -m app.cli.codeatlas --demo`：返回 `status=incomplete`，明确未完成真实编码任务，不请求网络。
- `python -m py_compile`：阶段0活动源码通过。
- 源码扫描：活动 `app/`、测试和依赖没有旧 Wiki/RAG 运行时导入；旧名称仅在迁移说明和防回归测试中作为历史边界出现。

阶段1的工作树工具、阶段2的隔离执行、阶段3的修改测试闭环和阶段4的恢复均未交付。
