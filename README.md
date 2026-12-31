# CodeAtlas

简体中文 | [English](README.en.md)

CodeAtlas 是一个 Python 编写的本地终端编程 Agent。它在你的电脑上运行，帮助读取和搜索代码、提出修改、等待审批，并保留可恢复的任务会话。

> 当前版本：`0.7.0rc1`，开发中预览版。尚未发布到 PyPI。

## 核心功能

- 在终端中进行一次性对话或持续会话
- 有边界地读取、搜索和分析工作区代码
- 修改和命令执行先展示预览，再逐项审批
- 持久化会话、结果核对和异常恢复
- 记忆、技能、Git 冲突和架构浏览
- JSONL 非交互模式，便于脚本调用

## 快速开始

需要 Python 3.12 或更新版本。获取本仓库源码后，在包含 `pyproject.toml` 的目录运行以下命令。不要通过同名 PyPI 包安装本项目。

### Windows PowerShell

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install .
.\.venv\Scripts\codeatlas.exe --check
.\.venv\Scripts\codeatlas.exe
```

### macOS / Linux

```sh
python3 -m venv .venv
.venv/bin/python -m pip install .
.venv/bin/codeatlas --check
.venv/bin/codeatlas
```

首次启动后输入 `/settings` 配置模型端点、模型名称和 API Key。可以先发送：“解释这个项目的入口，不修改文件。”模型请求需要联网，可能产生服务商费用。密钥使用系统凭据存储或环境变量，不要把密钥提交到仓库。

激活虚拟环境后可直接输入 `codeatlas`。开发源码时使用 `python -m pip install -e .`；升级使用该环境的 Python 执行 `-m pip install --upgrade .`，卸载执行 `-m pip uninstall codeatlas`。卸载不会删除项目外的个人配置和会话。

## 常用命令

| 命令 | 用途 |
| --- | --- |
| `/settings` | 配置模型和凭据 |
| `/sessions` | 查看持久化会话 |
| `--logs SESSION_ID` | 只读查看持久化执行日志，可用 `--log-type` 和 `--log-limit` 过滤 |
| `/approve` / `/deny` | 审批或拒绝操作 |
| `/memory` | 查看项目记忆 |
| `/skills` | 查看可用技能 |
| `/explain` | 查看架构和执行状态 |
| `codeatlas --chat --persist --prompt "任务"` | 非交互执行一次任务 |

完整使用说明见 [docs/USAGE.md](docs/USAGE.md)。架构和沙箱说明见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) 与 [docs/SANDBOX.md](docs/SANDBOX.md)。

## 支持范围与限制

- CI 配置覆盖 Windows、Linux、macOS 和 Python 3.12 / 3.14；本机已验证 Windows / Python 3.14，其他环境结果不能仅凭配置确定，详见 [发布准备](docs/PUBLICATION.md)。当前预览版不承诺稳定 API 或跨版本会话兼容性。
- Windows 本机命令执行需要 PowerShell 7；Linux / macOS 使用 Bash 或 POSIX sh。
- 本机执行使用当前用户的文件与网络权限，工作目录限制不是沙盒；只在可信项目中使用并保留备份。
- 模型服务会接收实际发送的任务上下文、代码和工具结果；使用前确认项目允许发送这些内容。
- Docker 隔离需要单独配置可信镜像和 Docker，模型访问需要自行配置。MCP 连接和多用户 Web 服务尚未实现。

## 开发检查

```sh
python scripts/quality_gate.py --report <项目外绝对路径>
python -m build --outdir <项目外绝对路径>
```

## 许可证

CodeAtlas 自有代码采用 [Apache-2.0](LICENSE)。第三方适配代码保留原许可证和署名，详见 [第三方声明](app/tui/assets/THIRD_PARTY_NOTICES.txt)。
