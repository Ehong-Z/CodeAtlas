# CodeAtlas

[简体中文](README.md) | English

CodeAtlas is a local terminal coding agent written in Python. It runs on your computer to read and search code, propose changes, request approval, and preserve recoverable task sessions.

> Current version: `0.7.0rc1`, an in-development preview. It is not published to PyPI yet.

## Features

- Interactive terminal conversations and one-shot tasks
- Bounded workspace reading, search, and code inspection
- Preview-first approvals for edits and command execution
- Persistent sessions, result reconciliation, and recovery
- Project memory, skills, Git conflict views, and architecture browsing
- JSONL non-interactive mode for scripts

## Quick start

Python 3.12 or newer is required. Download this repository and open a terminal in the directory containing `pyproject.toml`. Do not install an unrelated package with the same name from PyPI.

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

On first launch, use `/settings` to configure the model endpoint, model name, and API key. Try: "Explain this project's entry point without modifying files." Model requests require network access and may incur provider charges. Credentials use the system credential store or environment variables; never commit keys to the repository.

After activating the virtual environment, run `codeatlas` directly. For development, use `python -m pip install -e .`. Upgrade using the environment's Python with `-m pip install --upgrade .`, or uninstall with `-m pip uninstall codeatlas`. Personal configuration and sessions are retained outside the project.

## Common commands

| Command | Purpose |
| --- | --- |
| `/settings` | Configure the model and credentials |
| `/sessions` | Browse persistent sessions |
| `/approve` / `/deny` | Approve or reject an operation |
| `/memory` | View project memory |
| `/skills` | Browse available skills |
| `/explain` | Inspect architecture and execution state |
| `codeatlas --chat --persist --prompt "task"` | Run one non-interactive task |

See [docs/USAGE.md](docs/USAGE.md) for the detailed usage guide in Chinese. For architecture and sandbox details, see [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) and [docs/SANDBOX.md](docs/SANDBOX.md).

## Support and limits

- CI is configured for Windows, Linux, macOS, and Python 3.12 / 3.14. Local checks passed on Windows / Python 3.14; other environments are not established by the matrix alone. See [publication checks](docs/PUBLICATION.md) (Chinese). This preview does not promise a stable API or cross-version session compatibility.
- Local command execution on Windows requires PowerShell 7; Linux and macOS use Bash or POSIX sh.
- Local execution uses the current user's file and network permissions. Workspace boundaries are not a sandbox; use CodeAtlas only in trusted projects and keep backups.
- Model providers receive the task context, code, and tool results that are actually sent; confirm that your project permits this.
- Docker isolation requires a separately configured trusted image and Docker. Model access requires your own configuration. MCP connections and a multi-user web service are not implemented.

## Development checks

```sh
python scripts/quality_gate.py --report <absolute-path-outside-project>
python -m build --outdir <absolute-path-outside-project>
```

## License

CodeAtlas-owned code is licensed under [Apache-2.0](LICENSE). Adapted third-party code retains its original licenses and notices; see [THIRD_PARTY_NOTICES.txt](app/tui/assets/THIRD_PARTY_NOTICES.txt).
