# CodeAtlas 名称迁移

2026-11-18，项目正式命名为 **CodeAtlas**。安装包和主要终端命令统一为 `codeatlas`，项目目录统一为 `CodeAtlas`。

## 新名称

| 项目 | 名称 |
| --- | --- |
| 产品 | CodeAtlas |
| 安装包与终端命令 | `codeatlas` |
| JSONL 契约 | `codeatlas-cli/v1` |
| 环境变量前缀 | `CODEATLAS_` |
| TOML 配置表 | `[codeatlas]` |
| 默认配置目录 | 平台配置根目录下的 `codeatlas/` |
| 默认状态目录 | 平台状态根目录下的 `codeatlas/workspaces/<workspace_sha256>/` |

主要模块入口为 `python -m app.cli.codeatlas`。完成本地更新后，在项目虚拟环境重新安装并检查：

```powershell
cd D:/Files/zou/CodeAtlas
.\.venv\Scripts\python.exe -m pip install .
.\.venv\Scripts\codeatlas.exe --workspace . --check
```

## 兼容与已有会话

环境变量采用 `CODEATLAS_*` 名称；同一个设置同时提供新旧变量时，新名称优先，未提供新变量时回退到对应的 `CODING_*` 变量。旧命令 `coding-agent` 和模块入口 `python -m app.cli.coding` 继续作为兼容别名。旧 TOML 配置表 `[coding_agent]` 也继续接受，但一个文件同时包含新旧配置表时会被拒绝，避免来源歧义。新配置和自动化应使用表中的新名称。

默认配置和状态路径不自动回退到旧名称；可使用显式 `--config FILE` 或 `--state-dir PATH` 选取旧文件。旧 `.coding-agent` 目录继续受路径策略保护。

旧会话目录不会自动迁移。状态目录的哈希由规范化工作区绝对路径生成，因此把工作区从旧目录名移动到 `CodeAtlas` 后，也会获得新的默认状态目录。旧数据库及其记录继续保留；不要直接修改数据库中的工作区路径或把旧审批视为仍然有效。`--inspect` 和恢复流程会核对数据库绑定的工作区；显式指定旧 `--state-dir` 并不能让新路径继承旧会话。需要检查旧证据时，应保留与原工作区匹配的环境和状态副本。恢复流程不会重放副作用。

历史快照和原始验收日志保留创建时的名称，用于复核当时的状态。

## 本地迁移结果

主项目已移动到 `D:/Files/zou/CodeAtlas`，原目录已改名。项目虚拟环境随目录迁移，已重新安装 `codeatlas` 安装包；PowerShell、cmd 和 Bash 的虚拟环境激活路径已更新。

目录迁移后还重建了虚拟环境内的 pip 启动器，防止其继续引用旧目录。

## 本次验证

- 改名相关的配置、打包、CLI、兼容入口、持久化、路径策略、模型适配器和 Docker 后端专项测试共158项，全部通过。
- 29份当前文档中的31个本地 Markdown 链接目标全部存在；历史快照和旧学习计划未按当前架构重写。
- `compileall`、wheel 构建、新目录安装和 `codeatlas --check` 通过。
- 改名时全量测试共370项，记录17个错误和1项跳过：16个错误发生于临时 Git 仓库的 `git init`，1个错误为进程取消清理时关闭 stdin 的 `OSError: [Errno 22] Invalid argument`。这些错误在改名前已存在；后续修复与最新结果见 [回归错误修复与验收记录](../data/docs/CodeAtlas回归错误修复与验收记录.md)。真实 Docker 隔离仍需可用后端和可信镜像。
