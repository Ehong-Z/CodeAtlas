# 阶段2：安全执行底座

执行日期：2026-11-16。依据：知识库根目录《CodeAtlas总设计与实施路线》第0.4节、第7章和第13.2节。

当前状态：**阶段2代码已实施，真实容器隔离验收待完成**。本机未发现可用 Docker/Podman；真实隔离测试本轮跳过，因此不能将整个阶段2验收标为完成，也不能据模拟测试声称仓库代码已被真实隔离。

## 交付范围

本阶段把阶段0的独立审批语义接到受控执行入口，开放结构化 Python `unittest` 测试提议：

```text
宿主绑定身份、Run、工作区、策略版本与能力
  → 模型或 CLI 提议 run_tests
  → 生成有限工作区快照与 SHA-256 清单
  → 可信本地入口成功显示预览
  → 用户确认指定 operation_id
  → 再次核对授权、参数、隔离配置、有效期与当前快照
  → 原子消费一次性审批
  → 强制隔离后端执行缓存快照
  → 清理容器并记录终态回执
```

- `app/policy/authorization.py`：冻结 `AuthorizationContext`，由 `ExecutionPolicy` 决定只读、需审批或拒绝；仅开放固定测试动作，拒绝任意 Shell 和未知字段。
- `app/policy/approvals.py`：操作编号、会话绑定、成功预览、确认、拒绝、有限有效期、原子单次消费和终态回执；审批默认有效期300秒，上限3600秒。
- `app/execution/snapshot.py`：选择有限相对路径，捕获文件字节、目录和确定性清单，根据缓存字节生成 tar；确认及执行前重新捕获并比对指纹，实际发送的是本次已核验的缓存字节。
- `app/execution/backend.py`：统一 `ExecutionBackend` 与显式不可用后端；后端不可用时禁止退回宿主执行。
- `app/execution/process.py`：无 Shell 的有界进程控制，限制输入、输出与耗时，支持运行中取消并回收客户端进程。
- `app/execution/docker.py`：Linux Docker 实现，检查本地镜像和隔离能力，固定容器参数并清理容器。
- `app/execution/gate.py`：统一提议、预览、确认、快照复核、单次执行与摘要回执；拒绝后，同参数和同快照不重复请求审批。
- `app/tools/controlled.py` 与 `app/harness/runner.py`：模型只能提议测试，收到 `awaiting_approval` 后 Runner 暂停，并补齐该批工具调用的结果配对。Runner 使用可信注册表绑定的 Run ID，使审批、运行结果和事件一致。模型无批准或执行工具。
- `app/cli/codeatlas.py`：新增隔离后端检查和本地交互测试入口。

`paths` 必填，最多32个相对路径；测试发现目录必须位于选中的目录内。测试命令固定为 Python `unittest discover`，只允许设置发现目录及受约束的 `test*.py` 文件名模式。

## 快照边界

快照默认最多1000个文件、单文件1 MiB、总文件字节16 MiB、扫描10000条、路径深度64层、清单512 KiB。取消和截止时间在扫描及读取期间生效。

沿用工作区路径策略，拒绝越界、敏感文件、符号链接/junction 重解析点、多个硬链接和特殊文件；内部缓存及运行记录不能被显式选入。读取前后核验文件身份，读取期间工作区变化则拒绝。清单包含相对路径、文件哈希、大小、模式和目录，不把文件正文作为审批回执。

容器只得到明确选中的快照内容。项目依赖若不在快照内或可信镜像中，测试会失败；本阶段不会自动联网安装依赖，也不会扩大到整个宿主工作区。

## 隔离配置

使用 Python 3.12 或更高版本运行宿主工程。执行后端需要预先安装、由用户信任的 Linux Docker daemon 和本地镜像；镜像必须提供 `/usr/local/bin/python3`，并支持本项目的 Python 版本要求。镜像只接受 `sha256:` 加64位小写十六进制的本地不可变 ID，设置 `--pull=never`；拒绝镜像隐式 `Volumes`、`OnBuild` 或 ID 不匹配。

- 配置 `CODEATLAS_SANDBOX_IMAGE_ID` 指定可信本地镜像 ID；未配置时执行后端保持不可用。
- 可用 `CODEATLAS_DOCKER_EXECUTABLE` 指定工作区外可信 Docker 启动器的现存绝对路径；Windows 只接受 EXE。默认只查标准安装位置，不从仓库目录或 PATH 寻找启动器。
- Docker 客户端使用空临时配置及固定本地 socket，不继承宿主 Docker context、凭据、代理或远程 `DOCKER_HOST` 配置。
- 容器默认断网、不挂载宿主目录、不暴露 Docker socket；根文件系统只读，以 UID/GID `65534:65534` 运行，删除 capabilities，启用 `no-new-privileges` 并要求受限 seccomp。
- 工作副本放在32 MiB `/workspace` tmpfs，临时目录为16 MiB `/tmp` tmpfs；限制内存256 MiB、PID 64、CPU 1，配置无 swap、文件描述符及 core dump 限制。
- 默认测试耗时30秒、捕获输出12000字节；取消、超时和输出超限停止 Docker 客户端后仍独立尝试强制删除容器。清理可能额外耗时。

测试只修改容器内副本，不向宿主回写产物。容器与宿主共享内核，可信镜像、Docker daemon、内核及其隔离机制仍属于信任基础；审批不代替操作系统隔离。

容器删除成功可确认清理；只有客户端正常结束时，才允许用后续不存在查询确认清理。客户端请求曾被取消或中断且删除失败时，即使瞬时查询为空也返回 `unknown` / `cleanup_unconfirmed`，因为 daemon 可能稍后完成创建。未知回执保留容器名称；旧操作编号已被消费，不能重放或自动重试，需由可信入口核对实际状态。

## CLI

从项目根目录运行，以下仅引用已准备好的可信镜像，不安装 Docker、不拉取镜像：

```powershell
$env:CODEATLAS_SANDBOX_IMAGE_ID = '<可信本地 sha256 镜像 ID>'
python -m app.cli.codeatlas --backend-check
python -m app.cli.codeatlas --run-tests app tests --test-start tests --test-pattern 'test*.py'
```

`--backend-check` 只检查后端与镜像，不运行仓库代码；就绪退出0，不可用退出1。测试入口先显示完整操作与快照清单，然后要求在本地交互终端输入完整的 `approve <operation_id>`；其他输入拒绝。非交互输入或输出只产生预览和 `interactive_confirmation_required`，退出3，不执行测试。

测试成功退出0；拒绝、取消、测试失败或未知结果退出1；参数、授权、快照或审批冲突退出2。修改参数、工作区文件、隔离配置或会话身份会使旧审批失效。审批仅存在于当前进程和会话，不提供跨进程批准或重启恢复。

## 验收

本轮全量共 **131 项：130 通过，0 失败，1 跳过**。跳过项为真实 Docker 隔离验收；`python -m compileall -q app tests` 通过。CLI `--check` 返回阶段2配置，`--backend-check` 在当前未配置后端时返回 `unavailable`、退出1；非交互测试请求只预览、退出3。

```powershell
python -m unittest discover -s tests -v
python -m compileall -q app tests
python -m app.cli.codeatlas --backend-check
```

测试覆盖策略拒绝、审批预览失败与过期、绑定变化、并发单次消费、快照冲突和预算、模型提议暂停、非交互预览、有界子进程、Docker 参数及清理未知状态。进程测试仅运行受控测试夹具；模拟 Docker 响应不能证明真实容器隔离。

收尾审查修复了 Runner 与授权 Run ID 不一致、Docker swap 支持未严格核验、后端探针未转发取消/截止时间，以及中断的 daemon 请求被瞬时空查询误判已清理的问题；相应回归均经历失败后通过的验证。

真实隔离用例位于 `tests/test_docker_isolation.py`，要求显式设置 `CODEATLAS_SANDBOX_TEST_IMAGE_ID` 并具有可用 Docker；环境未满足时明确跳过。待用户准备好可信本地环境后，可运行：

```powershell
$env:CODEATLAS_SANDBOX_TEST_IMAGE_ID = '<可信本地 sha256 镜像 ID>'
python -m unittest discover -s tests -p test_docker_isolation.py -v
```

该用例在真实容器内检查非 root、宿主文件与凭据不可见、Docker socket 不可见、根目录写入失败、外部网络不可达、容器工作副本可写且宿主未回写。本轮尚未获得该用例通过的证据，阶段2隔离验收门槛保留为待完成。

## 后续边界

阶段3的受控补丁、Diff、定向修复循环与完成报告代码及本轮单元/CLI回归已交付，详见 `docs/PHASE3.md`；真实隔离端到端验收仍需可信本地后端。阶段4的持久化恢复，以及真实模型接入仍未交付。通用 Shell、网络、安装依赖、提交和推送不在本阶段开放范围内。
