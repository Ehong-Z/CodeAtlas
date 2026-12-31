# Docker 测试沙箱

Docker 后端只运行审批后的测试快照。本机 `run_command` 使用当前用户权限，不属于此隔离边界。

## WSL 与 Docker Desktop

WSL 可使用 Linux 原生 Docker CLI，或显式指定工作区外现存的 Windows `docker.exe` 绝对路径。后者通过 `/usr/bin/wslpath -w` 转换每次调用的独立配置目录，并固定连接 Windows 命名管道 `npipe:////./pipe/docker_engine`；转换失败立即拒绝，不回退到宿主执行。保留 `--config`，不继承用户 Docker context、凭据与代理配置，不使用 shell 包装器或 `eval`。Docker Desktop 必须提供 Linux Engine 和已信任的本地镜像；仍以实际后端隔离探针通过为准。

## 执行与资源

每次测试使用新容器。固定可信本地镜像，不自动拉取；不挂载宿主工作区，不联网，根文件系统只读，使用非 root 用户并移除 capabilities。现有资源上限继续为 256 MiB 内存、1 CPU、64 个进程、32 MiB 工作区 tmpfs 和 16 MiB `/tmp`。

实际测试保持 `create`、配置核验、`start` 的顺序。可信 bootstrap 先运行完整隔离探针，通过后才读取并解包快照，再启动项目测试。首行控制回执与用户输出分开核验和计量；用户输出上限保持不变。独立后端检查仍运行完整探针。

执行使用一个总截止时间，默认 30 秒，配置范围仍为 1–120 秒；诊断和清理共用另外最多 10 秒的调用预算，其中首次诊断最多 2 秒，为清理预留时间。取消执行不取消清理。进程收尾还受现有进程管理器的有界等待约束。

结果中的 `metrics` 记录容器创建数、Docker 调用数、快照字节数，以及工作、诊断、清理和整轮耗时。减少容器创建不等于已证明加速；比较需使用同机、同镜像和相同测试的实测样本。

## 失败与未知结果

删除前读取最新容器状态，并保存受限的 `diagnosis`。OOM 必须有 `OOMKilled` 证据，不能仅依据退出码 137。超时、取消、启动失败、测试失败和后端失联分别记录。保持关闭持久 Docker 日志；测试输出来自有界 attach 通道。诊断失败仍继续清理。

清理无法确认，结果继续为 `unknown`。恢复、核对和失败诊断都不会重新运行用户代码。`tests_run` 是测试运行器报告的数量；同一解释器中的恶意测试可以篡改运行器，不能把这个数字当作对恶意代码的独立执行证明。

## 控制器崩溃与确认清理

创建容器前将唯一名称、固定镜像和归属标签写入工作区恢复登记，创建成功后补充完整容器 ID。归属包含工作区、操作和会话身份。旧登记没有容器信息时，拒绝按名称前缀或广泛标签批量删除。

先配置与原操作一致的 Docker 后端，然后预览：

```text
codeatlas --persist --cleanup-container SESSION_ID OPERATION_ID
```

预览核验到完整容器 ID 后，会将身份补记到恢复登记，不删除容器。预览包含精确资源和确认令牌。确认后执行：

```text
codeatlas --persist --cleanup-container SESSION_ID OPERATION_ID --confirm-cleanup TOKEN
```

自定义 SQLite 状态目录使用原来的 `--state-dir`。`--non-interactive` 始终只预览。TUI 使用 `/cleanup-container SESSION_ID OPERATION_ID` 预览，再输入同一命令并追加令牌确认。

确认时重新核验资源；容器 ID、名称、镜像或任何归属标签不符就拒绝删除。已登记完整 ID 的容器已经不存在时，也需要确认放弃未知结果。若创建请求中断、只登记了名称，查询不到容器不能证明它之后不会创建成功：保留阻塞，不发确认令牌，待容器出现并取得完整 ID 后重新预览。清理确认后先持久化放弃记录，再解除该操作的工作区阻塞；原执行结果仍是未知，不写成测试成功。再次执行需要新的预览和审批。

## 源码依据

以下机制按 CodeAtlas 现有接口实现，没有引入上游运行时或容器池依赖。

- Testcontainers Python：参考[异常清理与生命周期](https://github.com/testcontainers/testcontainers-python/blob/346caf04f36f983ad91fe2d12ae3b0f4e88c5caf/src/testcontainers/core/container.py#L292)、[session 归属标签](https://github.com/testcontainers/testcontainers-python/blob/346caf04f36f983ad91fe2d12ae3b0f4e88c5caf/src/testcontainers/core/labels.py#L7)和[状态字段](https://github.com/testcontainers/testcontainers-python/blob/346caf04f36f983ad91fe2d12ae3b0f4e88c5caf/src/testcontainers/core/inspect.py#L57)。不引入需要 Docker socket 的 Ryuk 容器。
- OpenShell：参考[多字段资源身份核验](https://github.com/ai-openshell/openshell/blob/bcbb30f4014b31b0134bf7fe5d00326b459e2283/crates/openshell-driver-docker/src/lib.rs#L3060)和[启动状态诊断](https://github.com/ai-openshell/openshell/blob/bcbb30f4014b31b0134bf7fe5d00326b459e2283/crates/openshell-driver-docker/src/lib.rs#L5923)。不照搬自动重启策略。
- OpenHands 的[会话复用](https://github.com/OpenHands/software-agent-sdk/blob/514d7349156db350832a3aa40db3317525690423/openhands-agent-server/openhands/agent_server/docker_runtime/registry.py#L366)和 E2B 的[快照恢复](https://github.com/e2b-dev/runtime/blob/c26a7125d1ae6996a56f4d1441867d5e62a76227/packages/orchestrator/pkg/sandbox/sandbox.go#L2681)仅作为后续设计参考，本次未采用。

Testcontainers、OpenShell、E2B 对应提交的根许可证为 Apache-2.0，OpenHands SDK 为 MIT。若后续直接复制实质源码，应保留对应许可、版权及适用的 NOTICE 声明。借鉴机制不继承上游的安全保证；隔离仍依赖可信镜像、Docker 管理端和宿主内核。
