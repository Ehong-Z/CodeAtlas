# 阶段 6B：可信 Docker 执行后端

状态：2026-11-19 已在固定摘要的 Docker 官方 Python 镜像上完成真实验收，15项受限探针和8项真实场景全部通过，真实启用的全量432项全部通过、0跳过，修复版安装包跨目录复验及独立清理核对通过；详细证据见 [实施进度](PHASE6B_PROGRESS.md)。本轮采用现有镜像登记路线，仓库 Dockerfile 未实际构建。本文选择 Docker；当前实现不支持 Podman。

6B 复用现有 Policy、Approval、ExecutionGate 和完成报告，补齐运行时、镜像、Python 能力及实际隔离核对。后端未就绪时返回不可用，不能退回宿主执行。真实模型烟测仍属于 6A，Web 控制台仍属于 6C。

## 交付与门槛

| 工作项 | 本阶段交付 | 真实验收门槛 |
| --- | --- | --- |
| 6B-0 可信运行时与镜像 | 受信任启动器绝对路径、本地完整镜像 ID、版本与 Python 能力检查、最小镜像配方 | 实际 `--backend-check` 返回 `ready` 并保存证据 |
| 6B-1 隔离与健康探针 | 同一隔离策略用于健康探针与测试，资源有上限，清理结果可核对 | 受限容器实际满足身份、文件系统、网络及资源约束 |
| 6B-2 真实隔离回归 | 显式启用的真实 Docker 测试入口及清理、故障矩阵 | 可信镜像上的所有真实场景通过，不能以跳过或替身代替 |
| 6B-3 受控修复闭环 | 逐项审批、失败后有限修复、当前快照和实际测试证据 | 在真实后端完成补丁、测试、修复、拒绝、冲突和恢复场景 |

`ready` 是当前检查结果，不能单独代替完整的 6B 验收。后端身份中的镜像与隔离配置保持稳定，动态运行时版本和探针证据由检查结果的 `runtime` 提供，避免检查前后改变审批绑定。

## 运行策略

- Docker 启动器须为工作区外可信的绝对路径；Windows 使用 EXE。客户端固定本机 Docker endpoint，使用临时空配置，过滤外部 Docker context、凭据及 `DOCKER_HOST` 等环境影响。
- 镜像必须已在本机且由操作者审核，配置只接受 `sha256:` 加 64 位小写十六进制的本地镜像 ID。运行时使用 `--pull=never`，不自动安装 Docker 或下载镜像。
- 容器使用 Linux、UID/GID 65534、只读根文件系统、无网络、无宿主挂载、丢弃 capabilities、禁止新增权限和 seccomp。
- CPU 为 1、内存及 swap 上限为 256 MiB、进程数为 64；`/workspace` 和 `/tmp` 分别使用 32 MiB 和 16 MiB 的受限 tmpfs，另设共享内存、文件描述符、输出和时间预算。
- 工作区通过受限快照归档送入容器，只在容器临时副本中运行。容器写入不会自动回写源码，测试结果不等于补丁批准。
- 超时、取消和输出超限后仍必须清理容器。无法确认清理或执行结果时保留未知状态，先核对，禁止自动重放。

## 准备可信运行时

由操作者准备 Docker Desktop 或 Linux Docker Engine，并选择 Linux 容器。本文不代替运行时的安装授权或镜像来源审核。本次实测使用用户级安装的 Docker Desktop 4.99.0（245822）、客户端和 Engine 29.9.3，Linux/amd64、WSL2 内核；版本原始证据见 [docker-version.json](evidence/phase6b-20261119-real/docker-version.json)。Windows 用户级启动器示例，其他安装位置应改为实际可信绝对路径；常见系统级路径为 `C:\Program Files\Docker\Docker\resources\bin\docker.exe`：

```powershell
cd D:/Files/zou/CodeAtlas
.\.venv\Scripts\Activate.ps1
$dockerExe = Join-Path $env:LOCALAPPDATA "Programs\DockerDesktop\resources\bin\docker.exe"
if (-not (Test-Path -LiteralPath $dockerExe -PathType Leaf)) { throw "尚未准备可信 Docker 启动器" }
$dockerHost = "npipe:////./pipe/docker_engine"
& $dockerExe --host $dockerHost version
if ($LASTEXITCODE -ne 0) { throw "Docker 客户端或本机 Linux daemon 尚未就绪" }
```

Linux 使用实际可信的 Docker 绝对路径，后端连接 `unix:///var/run/docker.sock`。当前实现不接收任意远程 daemon 地址，也不把 Podman 视为兼容替代。

## 准备和登记镜像

可以直接登记已经审核的本地 Linux 镜像；它必须在 `/usr/local/bin/python3` 提供 Python 3.12+ 和 `json`、`tarfile`、`unittest` 等标准库，不含隐式 volumes 或 OnBuild。标准库测试是当前执行范围，项目依赖需要在另行审核的镜像中预置，运行时不执行安装。

仓库另提供 [最小 Dockerfile](../sandbox/Dockerfile)，没有应用源码、第三方依赖安装或下载步骤。`BASE_IMAGE` 没有默认值，由操作者提供已审核、已经加载到构建器可见本地存储的 `repository@sha256:<manifest_digest>`，不能使用浮动标签或猜测摘要。配方仅检查 Python 与标准库并设置普通用户。

下面是手工构建示例，不是自动执行脚本。`Read-Host` 的值必须来自实际审核记录：

```powershell
$baseImage = Read-Host "输入已审核且本地已存在的 repository@sha256:digest"
if ($baseImage -notmatch '^.+@sha256:[0-9a-f]{64}$') { throw "基础镜像必须使用完整固定摘要" }
$baseInspection = & $dockerExe --host $dockerHost image inspect $baseImage
if ($LASTEXITCODE -ne 0) { throw "本地缺少该基础镜像，请先由操作者审核并准备" }
$baseMetadata = @($baseInspection | ConvertFrom-Json)[0]
if ($baseMetadata.Os -ne "linux" -or $baseMetadata.Config.Volumes -or $baseMetadata.Config.OnBuild) { throw "基础镜像配置不满足要求" }
$evidenceDirectory = Join-Path $env:LOCALAPPDATA ("CodeAtlas\6B\" + (Get-Date -Format "yyyyMMdd-HHmmss"))
New-Item -ItemType Directory -Path $evidenceDirectory -Force | Out-Null
$imageIdFile = Join-Path $evidenceDirectory "sandbox-image-id.txt"
& $dockerExe --host $dockerHost build --pull=false --network=none --build-arg "BASE_IMAGE=$baseImage" --iidfile $imageIdFile --file .\sandbox\Dockerfile .\sandbox
if ($LASTEXITCODE -ne 0) { throw "镜像构建失败，不得登记为可执行后端" }
$imageId = (Get-Content -LiteralPath $imageIdFile -Raw).Trim()
if ($imageId -notmatch '^sha256:[0-9a-f]{64}$') { throw "构建结果不是完整本地镜像 ID" }
& $dockerExe --host $dockerHost image inspect $imageId
```

`--network=none` 限制构建中 `RUN` 的网络；它不控制构建器解析 `FROM` 元数据的所有网络行为。`--pull=false` 也不能作为整个 BuildKit 绝不连接 registry 的保证。需要严格离线构建时，操作者还应预先导入基础镜像并配置构建器和网络边界。本轮未执行上述构建命令，采用用户批准下载的官方镜像登记路线；仓库配方在真实 Docker 上的构建仍未验证。

仓库 manifest digest 与本地镜像 ID 不是同一字段：前者固定 registry manifest，后者是 `docker image inspect` 中的 `.Id`。CodeAtlas 运行配置接受后者；不要把 `repository@sha256:...`、RepoDigests 或标签直接填入 `CODEATLAS_SANDBOX_IMAGE_ID`。

如果直接使用审核后的现有镜像，以实际本地 ID 设置 `$imageId`，不必运行构建。至少登记以下信息到工作区外的验收目录：

| 记录 | 来源 |
| --- | --- |
| 启动器绝对路径、审核责任人 | 本机可信安装与操作者记录 |
| Docker 客户端和 daemon 版本 | `docker version` 与后端检查的 `runtime` |
| 基础镜像来源、manifest digest、审核说明 | 操作者批准的来源与镜像审核记录 |
| 最终本地 image ID | 构建的 iidfile 或 `docker image inspect` 的 `.Id` |
| Python 版本和实际隔离探针 | `--backend-check` 的 `runtime` 与结果 |
| 真实测试日志、时间及退出码 | 显式隔离测试运行 |

不要在记录中保存 API key、Docker 登录配置或宿主凭据。

本次经用户批准下载 `docker.io/library/python:3.14-slim` 的 Linux/amd64 固定 manifest，并以实际本地完整 image ID 登记；来源、索引摘要、平台摘要和本地 ID 见 [image-source.json](evidence/phase6b-20261119-real/image-source.json)。该次显式授权的准备操作不改变运行时 `--pull=never` 的约束。

## 检查和执行

配置使用本机实际值。后续命令中的 `$imageId` 必须来自前面的真实构建或登记：

```powershell
$env:CODEATLAS_DOCKER_EXECUTABLE = $dockerExe
$env:CODEATLAS_SANDBOX_IMAGE_ID = $imageId
$sampleWorkspace = Join-Path $env:TEMP "CodeAtlas-6B-sample"
New-Item -ItemType Directory -Path $sampleWorkspace -Force | Out-Null
codeatlas --workspace $sampleWorkspace --backend-check
if ($LASTEXITCODE -ne 0) { throw "隔离探针未通过，不能开始执行验收" }
```

检查返回 `ready` 时保存完整结果，包括稳定的 `backend` 身份，以及 `runtime.client_version`、`runtime.server_version`、`runtime.python_version` 和探针核对信息。任何缺失能力或不可确认的清理都应先处理；不要通过放宽策略、改成宿主运行或伪造版本绕过。

手工体验请在新建的最小样例工作区放入 UTF-8 源文件及标准库 `unittest` 测试；保持持久化状态目录位于该工作区外。不要把包含知识库、凭据或私人资料的整个 CodeAtlas 根目录作为测试快照：

```powershell
codeatlas --workspace $sampleWorkspace --persist --run-tests . --test-start tests --test-pattern "test*.py"
```

工具仍先生成测试计划并等待本地批准；交互终端须输入完整 `approve <operation_id>`。非 TTY 只预览并退出 3。补丁、修复和测试分别审批，预览后的文件变化会阻止执行。聊天使用方法见 [阶段6A](PHASE6A.md)。

## 真实隔离验收

默认单元回归不需要 Docker。真实验收必须显式使用本机已审核镜像：

```powershell
$env:CODEATLAS_SANDBOX_TEST_IMAGE_ID = $imageId
python -m unittest tests.test_docker_isolation -v
if ($LASTEXITCODE -ne 0) { throw "真实隔离验收失败，请检查日志和清理状态" }
```

未配置 `CODEATLAS_SANDBOX_TEST_IMAGE_ID` 时，这组测试跳过；已配置但 Docker、镜像或探针未通过时应失败，不能改成跳过来冒充验收成功。真实测试使用临时样例，不请求真实模型 API；假模型可以编排提议，Docker 测试执行不能替换成后端替身。

验收覆盖实际用户与隔离属性、宿主文件和凭据不可见、断网、只读根文件系统、容器写入不回写源码，以及时间、取消、输出上限后的清理。编码场景还需覆盖成功补丁与测试、失败后修复重测、逐项审批、拒绝、外部冲突和未知结果恢复。确切已交付测试及本轮是否运行，以 [实施进度](PHASE6B_PROGRESS.md) 为准。

`ready` 检查、真实测试全部通过、清理可确认且证据齐全后，才能把 6B 标记为真实验收完成。2026-11-19 已满足这组真实验收门槛：实际 Python 3.14.10、15项探针及清理确认均通过，8项真实测试全部通过、0失败、0跳过、退出0，详见 [backend-check.jsonl](evidence/phase6b-20261119-real/backend-check.jsonl) 和 [真实测试日志](evidence/phase6b-20261119-real/docker-isolation-tests.log)。真实模型烟测仍属于6A。

本机已安装包的健康复查可在项目根目录使用本次独立验收配置，不需要修改全局配置或工作区 `.env`：

```powershell
.\.venv\Scripts\codeatlas.exe --config .\docs\evidence\phase6b-20261119-real\acceptance-config.toml --workspace . --backend-check
```

该配置记录本机已审核的启动器和镜像；换机或更换镜像后须重新核对实际值。安装包跨目录真实worker核对脚本见 [verify_installed.py](evidence/phase6b-20261119-real/verify_installed.py)，最终结果和全部证据入口见 [acceptance-summary.json](evidence/phase6b-20261119-real/acceptance-summary.json)。

## 参考

- [阶段6总体计划](PHASE6_PLAN.md)
- [阶段6B知识库记录](../data/docs/CodeAtlas阶段6B实施记录.md)
- [Dockerfile 与固定摘要](https://docs.docker.com/reference/dockerfile/)
- [Docker 构建命令](https://docs.docker.com/reference/cli/docker/buildx/build/)
- [Docker 容器运行参数](https://docs.docker.com/reference/cli/docker/container/run/)
