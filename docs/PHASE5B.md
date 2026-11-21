# 阶段5B：安装与配置

日期：2026-11-17。

阶段5B在阶段5A稳定 CLI 契约之上，补齐本地安装入口、配置来源优先级、目标工作区解析和按工作区隔离的默认状态目录。运行时继续只使用 Python 标准库；`pyproject.toml` 仅提供 setuptools 构建元数据和控制台脚本声明。

## 安装入口

在 Python 3.12 或更高版本环境中，从项目目录安装：

```powershell
python -m pip install .
codeatlas --check
```

未安装时，模块入口保持兼容：

```powershell
python -m app.cli.codeatlas --check
```

控制台脚本 `codeatlas` 指向 `app.cli.codeatlas:main`。运行时第三方依赖为空；从源码构建需要 setuptools 68 或更高版本，pip 默认在隔离构建环境安装构建依赖。默认安装不启动 Web/API/RAG 服务，也不自动拉取 Docker 镜像。

## 配置优先级

每个配置项按以下顺序取值：

```text
命令行参数 > 环境变量 > TOML 配置文件 > 内置默认值
```

配置文件通过 `--config FILE` 或 `CODEATLAS_CONFIG` 指定；未指定时使用平台默认位置：Windows 为 `%APPDATA%\codeatlas\config.toml`，其他平台为 `$XDG_CONFIG_HOME/codeatlas/config.toml` 或 `~/.config/codeatlas/config.toml`。TOML 只允许 `[codeatlas]` 表及已知配置键，文件上限和路径检查由配置加载器执行。

配置中的相对路径相对 TOML 文件所在目录；环境变量和命令行中的相对路径相对启动目录。目标工作区默认为启动时当前目录，随后统一经过工作区路径策略解析。程序不自动加载工作区 `.env`。

## 持久化与状态目录

- `--persist`、`CODEATLAS_PERSIST=true` 或 TOML `persist = true` 启用持久化。
- `--no-persist`、`CODEATLAS_PERSIST=false` 或 TOML `persist = false` 选择内存模式；命令行优先级最高。
- `--state-dir PATH`、`CODEATLAS_STATE_DIR` 或 TOML `state_dir` 指定工作区外状态目录；提供状态目录会启用持久化，除非同级或更高优先级的 `persist = false` 明确关闭。命令行同时提供 `--state-dir` 与 `--no-persist` 时使用内存模式。
- 未指定状态目录但启用持久化时，系统使用平台状态根目录下的 `codeatlas/workspaces/<workspace_sha256>/`。

平台状态根目录：Windows 使用 `%LOCALAPPDATA%`（缺省为 `~/AppData/Local`），macOS 使用 `~/Library/Application Support`，其他平台使用 `$XDG_STATE_HOME` 或 `~/.local/state`。

`workspace_sha256` 是目标工作区规范化绝对路径（Windows 使用规范化大小写）UTF-8 字节的 SHA-256。这样不同工作区不会共享同一个 `state.sqlite3`，从不同 cwd 启动同一工作区仍定位到同一状态目录。

## 5A兼容性

5B不改变阶段5A的 JSONL 字段、命令名、终态和退出码。`--check` 额外报告 `stage=5B`、`previous_stage=5A`、`configuration_file`、`configuration_sources`、`configuration_precedence`、`default_state_directory` 和 `persistence_enabled`；恢复、审批和非交互预览语义保持不变。

## 跨 cwd 用法

```powershell
Set-Location C:\temp
codeatlas --workspace C:\work\sample --persist --check
codeatlas --workspace C:\work\sample --state-dir C:\work\agent-state --read README.md
```

安装后的入口不依赖当前目录中的 `app` 相对导入；工作区、配置文件和状态目录按上述来源分别解析。

## 验收记录

- 全量测试：320 项，319 项通过，0 失败，1 项真实 Docker 隔离测试跳过。
- `compileall` 通过，wheel 构建通过。
- 独立临时 venv 在 `--no-index --no-deps` 下安装 wheel 成功。
- 安装后从两个不同 cwd 针对同一绝对 workspace 运行 `codeatlas --check`：内存模式和 `--persist` 模式均退出0，报告 `stage=5B`、5A 契约，默认状态哈希一致。
- wheel 文件仅包含 `app` 包及安装元数据，不包含 `data/`、`tests/`、`.env` 或备份目录。
- 安装后传入无效 TOML 返回结构化 `invalid_configuration` JSONL，进程退出码和 `cli_exit_code` 均为2。

真实 Docker 隔离仍需可信本地镜像，跳过项不构成容器闭环验收结论。
