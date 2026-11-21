# SDD ledger — plan: docs/PHASE6_PLAN.md

日期：2026-11-19。范围：6B-0 至 6B-3。结论：已在固定摘要的 Docker 官方 Python 镜像上通过15项实际受限探针、清理核对和8项真实隔离及受控修复验收；真实启用的全量432项全部通过、0跳过，修复版安装包跨目录复验通过，独立核对无残留容器。6B真实验收完成。采用现有镜像登记路线，仓库 Dockerfile 未实际构建。机器可读汇总见 [acceptance-summary.json](evidence/phase6b-20261119-real/acceptance-summary.json)。

## 任务

| 任务 | 状态 | 验证 |
| --- | --- | --- |
| 可信运行时、镜像及 Python 能力核对 | 真实环境通过 | Docker Desktop、固定官方镜像、Python 3.14.10；实际返回 ready |
| 隔离策略、预算和清理 | 真实环境通过 | 15项探针全部为 true，cleanup_confirmed=true；异常清理真实测试通过 |
| 真实隔离及修复矩阵 | 8项全部通过，0失败、0跳过 | 显式可信镜像启用，真实测试进程退出0 |
| 镜像准备、操作说明与知识库 | 官方镜像已登记，文档同步；全量432项、安装包复验和独立清理核对通过 | Dockerfile构建未实测，不影响本次现有镜像登记路线 |

## 决定

- Ruling: 项目没有 Git 仓库，直接在现有目录实施，以本记录保存计划与验证证据，不执行依赖 Git 的技能脚本、建分支或提交。
- Ruling: 已有阶段6计划作为规格；补齐后端和验收交付，真实模型调用仍属于6A现场烟测，不在6B中自动请求。
- Ruling（此前离线阶段）: 当时 PATH 与标准安装位置未发现 Docker/Podman；有 WSL 可执行文件但没有发现 Docker 服务，因此先完成离线实现与验证，当时没有执行容器或拉取镜像。这一历史结果不能作为本次真实验收结果。
- Ruling（本次真实验收）: 用户已安装并启动 Docker Desktop，并明确批准下载 Docker 官方 Python 镜像、继续6B验收。按 Linux/amd64 固定 manifest 下载并登记实际本地完整 image ID；准备操作不改变执行后端禁止自动安装、自动拉取和宿主降级的约束。未请求真实模型 API。
- Ruling: 遵循当前并行协作要求，分别审查后端与真实验收边界；主流程负责集成和最终验证。
- Pre-flight: 镜像检查、运行探针和实际测试共享隔离参数；探针清理失败必须阻断 ready。后端身份保持稳定，动态版本与能力证据放在检查结果中，避免检查前后审批身份漂移。

## 此前离线验证（历史记录）

- 首轮探针回归：`python -m unittest tests.test_backend_probe tests.test_docker_backend -q`，30项通过；此前已观察新增测试失败。
- 回执与完成报告新增测试先出现缺字段失败，再补齐实现；清理未知的容器编号同样先失败再修复。
- 集成定向：`python -m unittest tests.test_backend_probe tests.test_docker_backend tests.test_completion tests.test_persistence tests.test_docker_isolation -q`，72项中64项通过、8项真实Docker测试跳过、0失败。
- 持久化版本字段限制长度与字符，检查字段仅允许已知布尔值；测试确认额外字段、路径及私密文本不落盘。
- 已新增最小镜像配方、操作验收说明及知识库记录，并同步 README、阶段6计划与总路线。
- 离线阶段最终全量：`python -m unittest discover -s tests -v`，431项中423项通过、0失败、8项真实 Docker 测试跳过。完整日志：`%TEMP%\codeatlas-phase6b-unittest.log`。保留此历史结果，不计为容器实测通过。
- `python -W error -m compileall -q app tests` 与 `python -m pip check` 通过；探针源码、内嵌真实隔离源码可编译，Dockerfile 的3条 JSON 指令可解析。48个本地文档链接全部有效。上述静态检查不代表镜像可实际构建。
- 使用 `python -m pip install --no-index --no-deps --no-build-isolation --force-reinstall .` 离线构建并重装 `codeatlas-0.5.0` 成功；安装日志：`%TEMP%\codeatlas-phase6b-install.log`。
- 在源码目录之外验证安装包实际来自 `site-packages`：`--check` 返回 `ok`、退出0；未配置后端时 `--backend-check` 返回 `isolation_unavailable`、退出1；显式有效格式镜像 ID 且没有 Docker 时返回 `docker_not_installed`、退出1；非 TTY stderr 为空。未请求模型、未执行容器。
- 最终独立只读审查未发现本轮新增的重要问题；真实测试入口经实际发现为8项，默认全部跳过。显式配置不存在镜像的独立入口检查为失败且0跳过，不能把后端不可用隐去。

## 2026-11-19 真实验收

本次在外部临时样例工作区运行，不打包私人知识库或宿主凭据。经用户明确授权准备镜像后，以实际完整本地 image ID 显式启用真实测试。

| 证据 | 实际结果 |
| --- | --- |
| 可信启动器 | 用户级安装的 `%LOCALAPPDATA%\Programs\DockerDesktop\resources\bin\docker.exe`；实际绝对路径见后端检查证据 |
| Docker运行时 | Desktop 4.99.0（245822），Client/Engine 29.9.3；Linux/amd64，内核 `6.18.33.2-microsoft-standard-WSL2`，见 [docker-version.json](evidence/phase6b-20261119-real/docker-version.json) |
| 官方来源 | `docker.io/library/python:3.14-slim`；实际下载固定引用 `docker.io/library/python@sha256:ac25e5afbfdb4a94ff99cc24b0345719210133144481480bcba6085efa36a341` |
| 索引摘要 | `sha256:9aaa474097d094040649f2162a627c0049b408f52138d980916788d80f04802f` |
| Linux/amd64 manifest摘要 | `sha256:ac25e5afbfdb4a94ff99cc24b0345719210133144481480bcba6085efa36a341` |
| 实际本地image ID | `sha256:ac25e5afbfdb4a94ff99cc24b0345719210133144481480bcba6085efa36a341`；由实际检查登记，未以标签代替，详见 [image-source.json](evidence/phase6b-20261119-real/image-source.json) |
| 后端健康检查 | `ready`、`execution_enabled=true`、Python 3.14.10，15项检查全部为 true，`cleanup_confirmed=true`，CLI退出0；见 [backend-check.jsonl](evidence/phase6b-20261119-real/backend-check.jsonl)，[stderr日志](evidence/phase6b-20261119-real/backend-check.stderr.log)为空 |
| 真实测试 | `python -m unittest tests.test_docker_isolation -v`；8项通过、0失败、0跳过，33.249秒，进程退出0，见 [docker-isolation-tests.log](evidence/phase6b-20261119-real/docker-isolation-tests.log) |

15项实际探针覆盖非root、只读根文件系统、两处tmpfs、工作区可写、断网、无Docker socket、seccomp、禁止新增权限、移除capabilities，以及内存、进程、CPU、文件和core限制。真实8项场景包括：

| 真实场景 | 结果 |
| --- | --- |
| 批准补丁后运行真实测试并产出完成证据 | 通过 |
| 拒绝审批与预览后冲突保持工作区不变且不执行 | 通过 |
| 输出超限停止真实测试并确认清理 | 通过 |
| 真实执行回执丢失后恢复未知状态且不重放 | 通过 |
| 真实测试失败后必须新批准修复和重测 | 通过 |
| 宿主文件、凭据与网络不可见，隔离属性符合要求 | 通过 |
| 运行中取消后移除容器及其子进程 | 通过 |
| 超时后移除容器及其休眠子进程 | 通过 |

### 现场发现与修复

- 首次实测暴露测试回执缺失：容器测试worker分别向stdout写结构化回执、向stderr写 `unittest` 总结，Docker复用两个流时到达顺序可能变化，总结可能落在回执之后。现有解析器要求唯一回执为最后一行，因此拒绝测试数量，不能形成完成证据；首次失败日志保留为 [docker-isolation-tests.initial-failure.log](evidence/phase6b-20261119-real/docker-isolation-tests.initial-failure.log)。
- 修复在容器bootstrap启动worker时使用 `stderr=subprocess.STDOUT`，将两路输出先合流，再由Docker传回。保留唯一回执、末行校验和输出预算，不放宽证据门槛。新增回归覆盖worker成功与失败两条分支；`python -m unittest tests.test_docker_backend tests.test_backend_probe tests.test_completion -q`，43项通过。修复后上述8项真实场景全部通过。
- 本次显式启用真实Docker的全量回归432项全部通过、0失败、0跳过，75.135秒、进程退出0；日志：[full-regression.log](evidence/phase6b-20261119-real/full-regression.log)。`python -W error -m compileall -q app tests` 与 `python -m pip check` 均退出0，日志：[compileall.log](evidence/phase6b-20261119-real/compileall.log)、[pip-check.log](evidence/phase6b-20261119-real/pip-check.log)。
- 修复版执行离线 `--force-reinstall` 后退出0，见 [package-install.log](evidence/phase6b-20261119-real/package-install.log)。在源码目录之外使用独立验收配置核对，确认导入来自虚拟环境 `site-packages`、源码目录未在导入路径中；安装包 [健康检查](evidence/phase6b-20261119-real/installed-backend-check.jsonl) 返回ready、15项检查及清理全部为true、退出0。
- 安装包实际worker的成功用例退出0、预期失败用例退出1，两者均正确记录 `tests_run=1` 和 `cleanup_confirmed=true`，整体烟测通过；见 [installed-package-smoke.json](evidence/phase6b-20261119-real/installed-package-smoke.json)。预期失败是核对失败回执的用例结果，不是验收失败。
- 所有测试结束后独立使用 `label=codeatlas.phase=6B` 查询容器，查询退出0、剩余0个；[remaining-containers.jsonl](evidence/phase6b-20261119-real/remaining-containers.jsonl)为空。汇总和每项退出码见 [acceptance-summary.json](evidence/phase6b-20261119-real/acceptance-summary.json)。

## 验收边界与后续

- 容器内测试属于不受信任代码，测试数量和退出状态不是任意业务语义的证明；完成报告仍保持 `business_semantics_proven=false`。本轮保留这一既有边界，不重新设计测试执行器。
- 本次通过官方镜像登记路线满足6B真实验收；仓库 Dockerfile 只具备此前静态检查，未实际构建，不将镜像下载或容器运行通过记为配方构建通过。
- 本次真实验收、全量回归与安装包复验均完成。真实模型烟测单独属于6A，未因Docker验收而完成；6C尚未开始。
