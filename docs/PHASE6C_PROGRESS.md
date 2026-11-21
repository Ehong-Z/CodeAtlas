# 阶段6C实施进度

日期：2026-11-19（Asia/Shanghai）。依据：[阶段6计划](PHASE6_PLAN.md) 的6C-0至6C-3。独立React/Vite控制台、本地HTTP/SSE服务、同源逐项审批与恢复闭环已实施并通过本轮所列验收。操作、构建和回滚说明见[阶段6C](PHASE6C.md)。

2026-11-20后续：启动后模型设置与CLI/Web真实模型闭环由[7A](PHASE7A_PROGRESS.md)跟踪；下列484项和浏览器记录仍是6C原始历史证据，不能替代7A真实模型验收。

## 实施清单

| 任务 | 状态 | 验收 |
| --- | --- | --- |
| 1 事件与任务运行桥接 | 已完成 | 复用ChatRunner、ChatConversation、SQLiteStore和ExecutionGate，持久事件身份一致；审批审计失败不放行，重启状态与CLI一致 |
| 2 本地HTTP/SSE服务 | 已完成 | 回环绑定、同源校验、CSRF、请求和连接预算、事件重连、静态资源隔离；真实HTTP组合回归通过 |
| 3 React/Vite控制台 | 已完成 | 任务、流式事件、工具、Diff、逐项审批、恢复与错误展示；3项前端测试与build:package通过 |
| 4 集成与交付 | 已完成 | 独立全量484项通过且0跳过；Chrome 158及应用内浏览器烟测通过，离线重装与隔离跨目录烟测通过，证据与构建/回滚/知识库文档已归档 |

## 决策与接口

- Ruling: 当前目录没有Git仓库，沿用现有项目目录并以本进度账本记录交付；不创建分支、不提交、不删除用户数据。
- Ruling: Python服务使用标准库HTTP与SSE，保留CLI零运行时依赖；前端独立放在`console/`，由Vite构建，生产资源交给本地服务读取。
- Ruling: 首版仅绑定`127.0.0.1`，默认同源，所有变更请求必须显式Origin和CSRF令牌；开发代理来源须由启动参数明确允许。
- Ruling: 任务运行复用已有Runtime和持久化，模型请求只在用户选择真实模型模式时发生；默认演示使用假模型和真实只读工具。
- Ruling: 浏览器审批只提交操作ID、目标快照与决定，实际预览、确认、执行、恢复和核对由原有门禁完成；不提供任意Shell或宿主执行入口。
- Ruling: 事件沿用`codeatlas-cli/v1`封套，以SQLite审计事件ID和序号为持久身份；断线只补发事件，刷新和恢复不自动重放副作用。服务重启后从审计摘要和已脱敏聊天历史恢复展示，未完成审批失效并须重新提议。
- Ruling: 同一工作区只运行单个Web服务实例和一个写入端；TaskManager阻止自身任务并发，不宣称实现跨进程锁。可写CLI任务不得与该工作区Web运行并行。
- Ruling: 审批意图持久化成功后才发布给等待线程；取消先置取消标记并唤醒，再写审计，关闭过程的审计失败不能放行旧批准。审批截止取Web等待上限与Gate原操作截止的较早值。
- Ruling: 中断恢复同步SQLite session状态和Web任务状态，保留原检查点；事件恢复统一`type`与`event_type`，避免摘要事件被错误分派成`custom`。
- Ruling: `status`、`report_status`与`approval_status`分别展示。实际补丁应用、审批通过、隔离测试有效和完整任务完成是不同事实，只有原有完成报告的证据满足条件才显示完成。

HTTP契约（服务端不得接受浏览器指定其他工作区或模型凭据）：

| 方法与路径 | 用途 |
| --- | --- |
| `GET /api/bootstrap` | 工作区、模型配置状态、可选工具、CSRF令牌 |
| `GET /api/tasks` | 当前工作区任务列表 |
| `POST /api/tasks` | `{request_id,prompt,mode,tool_name?,arguments?}`创建任务；mode为demo/model/tool |
| `GET /api/tasks/{id}` | 任务、聊天历史、审计事件、待审批预览及完成报告 |
| `GET /api/tasks/{id}/events?after=-1` | SSE事件；支持Last-Event-ID和序号去重 |
| `POST /api/tasks/{id}/messages` | `{request_id,prompt,mode?}`继续会话，先核对快照 |
| `POST /api/tasks/{id}/approval` | `{operation_id,snapshot_sha256,decision}`；decision为approve/deny |
| `POST /api/tasks/{id}/cancel` | 取消运行与待审批 |
| `POST /api/tasks/{id}/recover` | 恢复前快照及关联操作核对，不重放 |
| `POST /api/tasks/{id}/reconcile` | `{session_id,operation_id}`核对关联未知操作 |
| `GET /api/sessions`、`GET /api/sessions/{id}` | 与CLI共用的SQLite会话及只读审计记录 |

任务摘要至少包含`task_id,session_id,title,mode,status,report_status,approval_status,run_id,updated_at,workspace,active,error_code`；详情另含`messages,events,pending_approval,completion_report`。前端把任务状态、完成报告和审批状态分别呈现。

## 验证记录

本轮证据目录为`docs/evidence/phase6c-20261119`。此前6B的432项属于历史基线；本轮重新运行了包含真实Docker场景的全量回归，不能把两轮数字混用。

| 验证 | 本轮结果 | 证据 |
| --- | --- | --- |
| 独立全量Python回归 | 484项、105.859秒、全部通过、0失败、0跳过，包含8项真实Docker场景 | [full-regression.log](evidence/phase6c-20261119/full-regression.log) |
| 运行桥接定向测试 | 16项通过，覆盖审批拒绝/重复/过期/冲突、审计失败、关闭取消、未知回执、持久幂等和恢复 | `tests/test_web_tasks.py`；包含在全量回归 |
| 真实HTTP/SQLite集成 | 5项通过；CLI inspect与Web事件ID/序号/状态一致，批准真实写fixture，刷新与重连不重放 | `tests/test_web_integration.py`；包含在全量回归，后端明确为FixtureBackend |
| HTTP安全与传输 | Host/Origin/CSRF、JSON/头/游标边界、静态资源隔离及SSE回归通过 | `tests/test_web_server.py`；包含在全量回归 |
| 前端 | npm 3项测试通过，TypeScript检查、Vite构建及build:package通过 | `console/src/events.test.ts`、`console/package.json` |
| Chrome 158实际页面 | 演示、拒绝保持原文件哈希、批准后实际应用补丁通过；刷新、审计和响应式布局烟测通过 | [browser-api-evidence.json](evidence/phase6c-20261119/browser-api-evidence.json) |
| 实际Docker工具任务 | `tests_run=1`，15项受限检查及`cleanup_confirmed`均为true | [浏览器/API验收证据](evidence/phase6c-20261119/browser-api-evidence.json)；不由FixtureBackend代替 |
| 应用内浏览器 | 实际任务查看、恢复核对通过，浏览器日志0错误 | [浏览器/API验收证据](evidence/phase6c-20261119/browser-api-evidence.json) |
| 离线安装 | 本地wheel离线强制重装和隔离跨目录烟测通过：site-packages加载、入口help、3个assets、demo18条SSE、幂等及真实只读结果；0模型/0Docker请求 | [package-install.log](evidence/phase6c-20261119/package-install.log)、[installed-package-smoke.json](evidence/phase6c-20261119/installed-package-smoke.json) |

最终[验收摘要](evidence/phase6c-20261119/acceptance-summary.json)汇总上述结果与限制。清除已知旧构建资源后重新生成wheel，已核对包内仅包含当前3个assets，并再次离线重装和执行隔离跨目录烟测；SHA-256为`6fdd548dec945d9bf9e3486142f829467f09392994f0d9030ddb255031c3f792`。补充证据包括[wheel构建日志](evidence/phase6c-20261119/package-build.log)、[安装包烟测日志](evidence/phase6c-20261119/installed-package-smoke.log)、[前端测试日志](evidence/phase6c-20261119/frontend-tests.log)、[前端构建日志](evidence/phase6c-20261119/frontend-build.log)、[桌面截图](evidence/phase6c-20261119/desktop.png)和[窄屏截图](evidence/phase6c-20261119/mobile.png)。独立容器查询退出0且[结果为空](evidence/phase6c-20261119/remaining-containers.jsonl)，确认本轮验收容器无残留。

中间定向回归曾有92项关联测试通过、Web/HTTP组合52项通过；它们用于定位边界，不替代上述最终484项独立全量结果。

## 已核对的故障边界

1. 审批意图审计写入失败时没有发布`decision`，即使等待线程被唤醒也不能执行。
2. 取消/关闭审计失败时，取消标记已经置位，审批线程仍会被唤醒；后端不可用时无宿主降级。
3. 批准绑定操作ID与快照；重复决定返回冲突，外部修改保留原样并阻止旧操作。
4. 服务重启让未执行的旧审批失效，执行中无可靠回执的操作保持未知并要求关联核对；没有盲目重放。
5. `request_id`只持久保存摘要，重启后仍能识别重复请求；同编号不同内容返回409。
6. SSE使用持久sequence及event_id，恢复摘要的`type`与`event_type`一致；GET检查和断线重连不追加任务或执行事件。
7. 中断后Web与CLI读取同一session状态；状态同步复用旧检查点，不认可服务离线期间的外部文件修改。

## 数据与交付边界

SQLite审计事件仅保存有界脱敏摘要和受限Web元数据；完整live事件缓存可在重启时丢失。聊天历史另经消息校验和脱敏后保存正文及工具结果，不能把它描述为仅存哈希。新阶段没有新增数据库表，状态目录仍必须位于工作区外。

前端通过`npm run build:package`复制构建产物到`app/web/static`，Python wheel包含页面及assets，安装后服务不依赖Node。已记录从源码开发、同源部署、离线wheel构建/重装及保留旧wheel和状态备份的回滚路径，见[操作说明](PHASE6C.md)。

真实模型API本轮未请求；Firefox/Safari未测试；仓库Dockerfile未构建。当前真实隔离证据来自已审核、固定本地ID的现有镜像。首版本地服务没有远程身份认证、多用户授权或跨进程写入协调。

## 页面风格优化补充

2026-11-19按Ekko Studio参考完成页面调整：窄导航、会话侧栏、灰绿色模式卡、金色选中边、圆角输入区，以及浅深主题、搜索与折叠。待审批强制显示检查器，工具表单增高时可滚动且不遮挡提交按钮。

本次前端3项测试、类型检查和生产构建通过；实际浏览器14项交互检查、5组响应式尺寸、fixture补丁拒绝/手机批准及离线安装烟测通过，浏览器0错误和0警告。本次不请求模型、不运行Docker；前文484项仍是此前功能全量结果。新wheel已经重装到项目虚拟环境，SHA-256为`f641ae3dbb206810be8c4374bc97bc11a14502b3f8c8100d838def6dd10cbae4`。操作方式、截图与证据见[页面优化验收](evidence/phase6c-style-20261119/README.md)。
