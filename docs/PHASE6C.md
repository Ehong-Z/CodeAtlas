# 阶段6C：本地 Web 控制台与审批恢复

日期：2026-11-19。实现和本机验收已完成；本轮独立全量回归484项全部通过、0失败、0跳过，包含8项真实Docker场景。前端3项测试和`build:package`通过；Chrome 158及应用内浏览器完成所列烟测。完整证据和仍未验证的范围见[实施进度](PHASE6C_PROGRESS.md)。

6C在既有Runtime、SQLite、ExecutionGate和CLI事件协议之上提供本地页面。默认演示只使用假模型和真实只读工具；补丁与测试经过原有预览、逐项批准、快照核验和隔离后端。真实模型必须显式选择，本轮没有请求模型API。

## 交付模块

| 位置 | 职责 |
| --- | --- |
| `console/` | 独立React/Vite工程，显示任务、流式事件、聊天历史、工具结果、Diff、逐项审批与恢复入口 |
| `app/web/__main__.py` | `codeatlas-web`入口，共用CLI配置和工作区外SQLite状态目录 |
| `app/web/server.py` | 标准库HTTP/SSE、Host/Origin/CSRF校验、请求预算和受限静态文件服务 |
| `app/web/tasks.py` | 线程任务、请求幂等、审批等待、取消、状态恢复及关联操作核对 |
| `app/cli/contract.py` | CLI与Web共用`build_event`和`codeatlas-cli/v1`封套 |
| `app/runtime/chat.py`、`conversation.py` | 有界模型循环、工具协议、脱敏聊天历史和快照恢复 |
| `app/tools/chat.py`、`app/execution/gate.py` | 复用工具注册表及preview/confirm/execute路径，无浏览器直写入口 |
| `app/harness/persistence.py`、`recovery.py` | SQLite单一事实来源、有界审计摘要及保守恢复 |
| `tests/test_web_tasks.py`、`test_web_server.py`、`test_web_integration.py` | 运行桥接、HTTP安全及真实HTTP/SQLite组合回归 |

Python运行时继续使用标准库，不因控制台增加Python第三方运行依赖。前端构建产物放入Python包，安装后的服务不需要Node运行。

## 启动本地服务

在项目根目录使用现有虚拟环境。`--workspace`是要操作的源码目录，`--state-dir`必须位于该工作区之外；不要把整个私人知识库作为容器测试输入。

```powershell
Set-Location -LiteralPath 'D:/Files/zou/CodeAtlas'
.\.venv\Scripts\python.exe -m app.web --workspace 'C:\work\codeatlas-sample' --state-dir 'C:\work\codeatlas-state' --port 8765
```

打开`http://127.0.0.1:8765`。已安装包也可运行：

```powershell
codeatlas-web --workspace 'C:\work\codeatlas-sample' --state-dir 'C:\work\codeatlas-state' --port 8765
```

初次从源码使用前需完成下文前端构建。默认优先读取包内`app/web/static`，其次读取源码`console/dist`；也可用`--static-dir`明确指定构建目录。页面静态服务只提供构建入口与允许的`assets`文件，不提供任意工作区文件下载。

本机6C验收所用最小工作区为`docs/evidence/phase6c-20261119/workspace`，状态目录为项目外的`../CodeAtlas-6c-acceptance-state`。沿用已审核6B后端配置的启动示例：

```powershell
.\.venv\Scripts\python.exe -m app.web --workspace .\docs\evidence\phase6c-20261119\workspace --state-dir ..\CodeAtlas-6c-acceptance-state --config .\docs\evidence\phase6b-20261119-real\acceptance-config.toml --port 8765
```

这份配置包含当前机器已登记的Docker启动器和固定镜像ID；换机不能直接视为可信。后端准备、15项探针和镜像登记见[阶段6B](PHASE6B.md)。未配置或检查失败时，受控操作停在不可用状态，不降级为宿主执行。

服务只允许绑定`127.0.0.1`。本阶段使用单个服务实例，同一工作区一次只运行一项任务；不提供跨进程协调锁。使用同一工作区时，不并行启动第二个Web服务或可写CLI任务。浏览器页面可以重连，不能把多标签页理解为多个独立写入权限域。

## 三种使用方式

| 模式 | 行为 | 前提 |
| --- | --- | --- |
| 演示 `demo` | 假模型产生流式文本，实际调用注册表中的`list_files`等只读能力 | 默认模式，不请求真实模型 |
| 真实模型 `model` | 复用`OpenAICompatibleModel`与原有有界ChatRunner，可提议已登记工具 | 服务端明确配置端点/模型，用户在页面选择真实模型 |
| 手工工具 `tool` | 用户选择工具并提交JSON参数，经相同Runtime和门禁执行 | 仅工具注册表中的名称；补丁与测试仍须逐项批准 |

创建任务需要`request_id`、`prompt`、`mode`；手工工具另加`tool_name`、`arguments`。页面生成请求编号，同编号同请求内容重试不重跑，同编号不同内容返回409。继续会话也有独立请求编号，并先核对当前工作区与持久快照。

只读工具参数示例：

```json
{"path":".","max_entries":30}
```

选择`propose_patch`时，`base_sha256`必须来自目标文件当前完整字节的SHA-256。仅提议修改已有UTF-8文件，示例中的占位值必须换成实测值：

```json
{"changes":[{"path":"module.py","base_sha256":"<当前文件的64位小写SHA-256>","content":"value = 2\n"}]}
```

可在本地核对基准值：

```powershell
(Get-FileHash -LiteralPath 'C:\work\codeatlas-sample\module.py' -Algorithm SHA256).Hash.ToLowerInvariant()
```

选择`run_tests`时，指定要进入隔离快照的范围和标准库测试计划：

```json
{"paths":["module.py","tests"],"start_directory":"tests","pattern":"test*.py"}
```

手工工具每次创建独立任务。补丁任务成功和后续独立测试任务成功，不会自动拼成同一次运行的完整编码目标证明。模型模式在同一运行中仍须为补丁、测试及后续修复分别提议和获得批准。

2026-11-20的7A新增启动后“模型设置”，可在页面填写DeepSeek或自定义兼容接口的端点、模型名、推理强度及API Key。密钥只保存在当前服务内存，重启需重新填写；设置接口受原有Host/Origin/CSRF校验，任务运行期间禁止切换，切换端点不会继承旧密钥。保存只更新配置，仍需显式选择“真实模型”并发送任务。原有CLI环境变量/TOML启动配置继续可用；页面内存配置不自动传给独立CLI。浏览器不能指定工作区或任意Shell。使用步骤及验收状态见[7A实施进度](PHASE7A_PROGRESS.md)。

## 审批、状态和恢复

审批卡片显示操作ID、目标快照、修改路径、基准哈希、Diff或测试计划。POST仅提交`operation_id`、`snapshot_sha256`、`decision`，不能用浏览器回传的新参数改变已经预览的操作。审批意图必须先成功持久化，等待线程才获得决定；审计失败不会放行。

等待截止不超过原Gate操作的`created_at + ttl_seconds`。默认最多等待300秒；拒绝、过期、取消、重复决定、目标快照不匹配或预览后的工作区变化都会阻止旧操作执行。批准本身不保证后端就绪；受控执行前仍须检查后端。

| 字段 | 表达的事实 | 示例 |
| --- | --- | --- |
| `status` | 任务运行结果 | `running`、`awaiting_approval`、`incomplete`、`completed`、`denied`、`conflict`、`unknown`、`interrupted` |
| `report_status` | 完成报告的展示状态 | `progress`、`waiting`、`ready`、`blocked`、`failed`、`dropped` |
| `approval_status` | 当前运行的审批状态 | `none`、`pending`、`approved`、`denied`、`expired`、`cancelled`、`conflict` |

只读演示可以正常结束，同时仍为`status=incomplete`、`report_status=blocked`；批准补丁后`approval_status=approved`也不表示测试有效或`is_complete=true`。完成判断依赖原有完成报告的实际变更、测试、后端和当前快照证据。

任务ID等于聊天session ID，CLI `--sessions`/`--inspect`与Web读取同一SQLite。每次运行的操作会话独立保存，通过聊天事件关联；未知操作核对只能引用当前任务的关联会话。

“恢复并核对”复用`ChatConversation`与`RecoveryManager`，重新核对工作区和关联操作，不执行旧补丁或测试。服务重启使未完成审批失效；未执行的旧提议取消，执行中但无可靠回执的操作保持`unknown`并要求核对。恢复同时同步持久session状态，CLI与Web不会各自显示不同终态；保存中断状态时保留旧检查点，不把外部修改当作新的可信基线。

## 事件与数据边界

- SSE `id`使用SQLite持久`sequence`，JSON封套`event_id`使用同一条持久审计事件ID；`Last-Event-ID`或`after`只请求更晚的序号。
- GET任务、事件、会话检查和SSE重连均为只读；刷新不会重新发起工具、批准或执行。重启后事件`type`与`event_type`保持一致。
- SQLite事件只保存既有有界脱敏摘要及受限Web元数据。完整流式文本、Diff预览等live事件可暂存在有界内存缓存，重启后以审计摘要展示，不能声称完整live事件逐字持久化。
- 聊天历史通过独立校验保存脱敏消息正文和工具结果，不是仅有哈希的事件摘要。历史最多256条、序列化预算512 KiB；凭据值按既有规则脱敏，状态目录仍应作为本地项目数据保护。
- 未知结果不能通过重连重放。先检查关联操作、回执和当前文件，再决定是否重新提议；重新提议重新取得操作ID、快照与批准。

## 同源和开发方式

生产页面与API由同一服务提供。服务校验Host、明确的Origin和`X-CodeAtlas-CSRF`令牌；所有POST都需要校验，外站来源、重复关键头、无效/超限JSON与无效游标会被拒绝。令牌通过同源`/api/bootstrap`获取，重启后需要刷新。首次本地HTTP设计没有远程登录、跨用户授权或公网部署能力。

前端开发时，在两个终端分别运行：

```powershell
.\.venv\Scripts\python.exe -m app.web --workspace 'C:\work\codeatlas-sample' --state-dir 'C:\work\codeatlas-state' --port 8765 --dev-origin http://127.0.0.1:5173
```

```powershell
Set-Location -LiteralPath 'D:/Files/zou/CodeAtlas/console'
npm ci
npm run dev
```

Vite固定本机5173端口，将`/api`代理到8765；开发来源须由服务启动参数显式允许。`npm ci`是依赖准备步骤，缓存缺失时会联网；它不属于下面的Python离线安装验收。`npm run preview`仅预览构建，不替代带API代理的开发流程或Python生产服务。

## 构建、离线安装和回滚

先运行前端校验与分发构建：

```powershell
Set-Location -LiteralPath 'D:/Files/zou/CodeAtlas/console'
npm test
npm run build:package
```

`build:package`执行TypeScript检查及Vite构建，把`console/dist`复制到`app/web/static`。只有生成`dist`而未暂存包内静态文件，不能保证安装后的控制台可用；Python包通过package-data包含入口和assets。

以下Python构建要求当前环境已备齐setuptools等构建工具，不进行网络依赖安装：

```powershell
Set-Location -LiteralPath 'D:/Files/zou/CodeAtlas'
.\.venv\Scripts\python.exe -m pip wheel --no-index --no-deps --no-build-isolation --wheel-dir .\docs\evidence\phase6c-20261119\wheelhouse .
.\.venv\Scripts\python.exe -m pip install --no-index --no-deps --force-reinstall .\docs\evidence\phase6c-20261119\wheelhouse\codeatlas-0.5.0-py3-none-any.whl
.\.venv\Scripts\codeatlas-web.exe --help
```

包版本当前仍是`0.5.0`，不要仅凭版本号区分6B/6C构建。升级前在工作区外保留旧wheel及其SHA-256，并在停止服务后备份完整状态目录。安装后从源码目录外启动安装的`codeatlas-web.exe`，验证模块来自`site-packages`、包内页面可访问、bootstrap返回正确工作区，并用demo完成一次持久会话。源码目录内导入成功不能代替安装包验收。

回滚先停止Web服务与可写CLI入口，再从保留的本地wheel离线重装；不要删除用户工作区或状态目录，不要把审批、补丁或测试回放成“恢复”。本阶段未新增数据库表，已有事件中新增字段为受限摘要元数据；旧程序对新状态值的表现仍应先在备份副本核验。如果旧版本不兼容当前库，保留当前库作为证据，使用升级前独立备份或新的状态目录，不能直接覆盖唯一状态副本。

## 本轮验收及限制

2026-11-19的独立全量回归为484项、105.859秒、全部通过且0跳过，包含8项真实Docker测试。另完成前端3项测试、`build:package`、Chrome 158上的demo/拒绝/批准，以及实际隔离测试`tests_run=1`、15项检查和`cleanup_confirmed=true`；应用内浏览器完成实际任务查看、恢复核对并确认浏览器日志0错误。

Chrome拒绝路径核对原文件哈希不变；批准路径实际应用补丁。真实Docker结果与FixtureBackend单元测试证据分开记录。HTTP集成测试验证CLI/Web同一事件身份、审批写入、拒绝、GET/SSE无副作用、重启与幂等，不能替代浏览器或Docker实测。

[离线安装后的隔离跨目录烟测](evidence/phase6c-20261119/installed-package-smoke.json)确认从site-packages加载、`codeatlas-web --help`成功、3个包内assets可访问、demo产生18条SSE、幂等重试及真实只读工具结果通过；该烟测请求真实模型0次、Docker0次。[浏览器/API明细](evidence/phase6c-20261119/browser-api-evidence.json)另保存Chrome及应用内浏览器场景、实际工具回执和CLI/Web事件身份对比。

本轮未请求真实模型，未测试Firefox/Safari，未构建仓库Dockerfile。已登记镜像上的通过结果不能扩展为上述未验证项目。完整日志及浏览器/安装包证据入口见[阶段6C实施进度](PHASE6C_PROGRESS.md)。
