# CodeAtlas 灰阶终端设计与实现交付

日期：2026-11-20。本轮把已批准的终端方案接入 `app/tui/`，并提供同一视觉方向的 PNG、GIF、可编辑 SVG、组件图库和自包含 HTML 预览。启动页与状态面板中的模型、会话、执行环境读取本机观测快照，不使用示例值。任务、请求、日志、预算、操作编号和哈希的流程小样仍为**设计预览**，不代表真实执行。运行时只显示实际配置、检查与事件；没有数据时显示未检测、暂无记录或未知。

本地交付可查看 [总览](overview.png)、[罗盘特写](compass-detail.png)、[120 列欢迎页](01-welcome.png)、[80 列欢迎页](01-welcome-80.png)、[首次发送](05-first-message.png)、[运行](02-running.png)、[审批](03-approval.png)、[恢复](04-recovery.png) 与 [UI15 / Live6 / Explain6 图库](component-gallery.png)。[HTML 预览](compass-preview.html) 是独立设计样例，不执行命令，也不是 CLI 的网络前端。

## 一个视觉方向

罗盘以八角航海风向玫瑰为主体：四个长尖、四个短尖，其中主尖最长。单圈细外框、四方位与八刻度保持固定，星芒顺时针旋转。盘面倾斜 12°，固定左上光源，以哑光银灰切面和最多一行暗下沿表达浅浮雕厚度；黑色盘面保持留白。没有独立叠加的磁针、度数数字、杂点盘面或陀螺仪环。字标保留静态挤出厚度，会话开始后收起品牌区域。没有操作系统标题栏，分隔线只用于输入、审批和信息层次。

宽屏欢迎页使用五行字标，较窄终端缩成单行；实际终端在宽度不足 80 列或高度不足 28 行时隐藏指南针，优先保留任务与输入。80 列、120 列导出使用 9×20 px 字符单元、16 px Cascadia Code 与 Microsoft YaHei 中文回退。终端字体仍由用户控制，图片尺寸不构成终端字体设置。

底部保留“从一个具体任务开始。”、任务输入和快捷键；欢迎页不展示任务示例。引导区为两行，随输入区保持贴底。

| 角色 | 灰阶 |
| --- | --- |
| 背景 | `#0C0C0C` |
| 正文 | `#E8E8E8` |
| 次级文字 | `#A6A6A6` |
| 说明文字 | `#6B6B6B` |
| 分隔线 | `#303030` |
| 焦点与高光 | `#F5F5F5` / `#FFFFFF` |
| 静态字标厚度 | `#444444` / `#242424` |

运行时用状态文字和符号表达运行、完成、待审批、失败与未知；灰度不是唯一信息来源。Diff 保留 `+` / `-`，审批和核对保留完整 ID、目标与哈希。数据层有界截断时显示来源与截断标记。

## 指南针运行接口

`app/tui/compass.py` 提供：

```python
compass_frame(width: int, height: int, elapsed: float = 0.0,
              animate: bool = True) -> str
```

轮廓与星芒切面在导出时计算，运行时只缓存读取 `app/tui/assets/compass.json`。版本 2 资源保留原纯文本帧，增加同源的灰度色表与逐帧字符片段；欢迎正文读取片段保留逐字符灰度，灰度单独变化时也更新渲染。纯文本接口继续返回相同尺寸的字符串。没有 Pillow、图像转换库或 ASCII Magic 运行依赖。罗盘仅含可打印 ASCII，密度字符局限于星芒切面，主尖通过长度和形状辨认。字标与终端其他组件可使用终端支持的 Unicode 字符。

| 参数 | 值 |
| --- | --- |
| 宽屏字符区 | 36×17 |
| 窄屏字符区 | 24×12 |
| 循环 | 80 帧，10 fps，8 秒 |
| 视角 | 正交投影、倾斜 12°，补偿字符宽高比；下沿最多一行厚度 |
| 星芒半径比例 | 主尖 1，其余正向尖 0.8，斜向短尖 0.48 |
| 光源 | 固定左上，旋转时重算切面明暗 |
| 静态模式 | `animate=False` 固定第 0 帧，主尖朝北 |
| 固定锚点 | N / S / W / E 与中心 `+` |

请求区域大于资源时以整数中心填充；小于资源时以同一中心裁切。非空结果严格等于请求行数和列数；任一维为 0 返回空串；负尺寸报错。调用者用自己的单调时钟传入 `elapsed`。方位字母、盘框、刻度和中心不随帧旋转。宽窄版分别绘制，窄版减少切面纹理；120/80 个可绘制列的预览中，罗盘起点分别为第 78/50 列、第 1 行，对齐同尺寸欢迎布局。Windows 80 列控制台会保留最后一列、报告 79 个可绘制列；运行时也支持这个宽度，罗盘相应左移一列。

GIF 为整页欢迎布局的循环样例：[120 列](compass-loop.gif)、[80 列](compass-loop-80.gif)。两份均显式保留 80 个 100 ms 帧、总长 8000 ms、无限循环。较窄字符网格可能产生相同相邻姿态，仍保留原始定时帧。普通终端不会播放 GIF，而是调用以上字符接口。

## 实际 CLI 行为

三路 `stdin`、`stdout`、`stderr` 均为终端且没有显式命令时，CLI 默认进入 TUI；`--tui` 显式进入并要求三路 TTY。显式 `--chat`、`--check` 与非 TTY 维持原有路径，管道可使用 `--chat --prompt`。绘图输出到 stderr，结束时 stdout 仍返回一条 chat 终态事件。TUI 默认持久化，并尊重配置、环境与 `--no-persist`。

首次非空发送后收起欢迎页；空发送保留当前画面。运行中草稿可编辑，不能排队发送。取消必须等待执行层返回清理和最终状态，界面停止动画不代表清理完成。`CODEATLAS_REDUCED_MOTION=1` 或 `/motion` 可关闭欢迎动画，保留静态朝北；HTML 预览另遵守浏览器减少动态效果偏好。

| 快捷键 | 行为 |
| --- | --- |
| Enter | 发送任务；菜单中打开选项；审批中提交独立字段 |
| Alt+Enter | 输入换行 |
| Ctrl+P / 空输入时 `/` | 打开或切换命令菜单 |
| Tab | 切换焦点 |
| PgUp / PgDn | 滚动会话或视图 |
| End | 返回跟随最新内容 |
| Esc | 关闭菜单或返回主视图；收起审批不会批准 |
| Ctrl+C | 运行中请求取消；空闲时清空草稿 |
| Ctrl+D | 安全取消、等待清理并退出 |

| 命令 | 入口 |
| --- | --- |
| `/view`、`/help` | 视图总览、数据约定与快捷键 |
| `/sessions`、`/session ID` | 保存会话列表与只读浏览 |
| `/files [path]`、`/file path` | 目录与文本文件预览 |
| `/git [status\|diff\|history\|conflicts]` | 当前仓库状态、Diff、历史与冲突 |
| `/resolve ours\|theirs\|base path` | 生成冲突草稿；应用仍需审批 |
| `/tools`、`/run`、`/requests` | 工具、执行与脱敏请求检查 |
| `/status [check]` | 配置状态；`check` 请求实际后端检查 |
| `/metrics` | 实际事件的预算、趋势与分布 |
| `/explain architecture\|sequence\|state\|flow\|timeline\|trace` | 六类解释图 |
| `/new`、`/resume ID` | 新会话、核对后恢复聊天 |
| `/recover ID`、`/reconcile session operation` | 恢复证据与核对记录 |
| `/approve`、`/deny` | 聚焦空审批字段、拒绝当前审批 |
| `/motion`、`/exit` | 切换动画、退出 |

审批字段初始为空，不复用任务历史或预填批准命令。必须精确输入 `approve <完整 operation_id>`；空白、前后空格、其他操作编号、过期授权不能授予权限。补丁、测试、修复分别审批，实际执行仍经过 Policy、Approval、ExecutionGate 和快照校验。恢复与核对不重放操作，不恢复旧审批。`unknown` 与工作区冲突使用不同状态，核对仅记录事实，不直接承诺解除阻断。

## UI15、Live6、Explain6 对应关系

这 27 个家族加欢迎页的三个融合参考对应 30 项视觉参考。组件名称用于设计索引，不代表额外云服务或后台能力。图中所有小样为明确标记的设计数据。

| 分组 | 组件家族 | 实际入口或含义 |
| --- | --- | --- |
| UI01–03 | Command Palette / Spinner Set / Chat Thread | 命令导航、实际等待状态、会话事件 |
| UI04–06 | Terminal Session / Infra Plan and Apply / Modal Dialog | 受控日志、操作计划与回执、独立审批区域 |
| UI07–09 | Test Suite Dots / Compiler Warnings / File Tree | 每个点为一次实际测试批次、实际日志诊断、工作区树 |
| UI10–12 | Git Log Graph / API Request Inspector / Inbox List | 有限 Git 历史、脱敏请求元信息、保存会话 |
| UI13–15 | Merge Conflict Resolver / Process Tree Live / Form Validation Errors | 冲突草稿审批、受管进程记录、命令与审批校验 |
| Live01–03 | Sparkline Panel / Status Page / Donut Chart | 已观测耗时、配置与检查分离、实际预算比例 |
| Live04–06 | Live Line Chart / Contribution Heatmap / Histogram | 可见字符速率、事件活动、耗时分布 |
| Explain01–03 | Architecture Map / Sequence Diagram / State Machine | 有界静态导入、实际调用顺序、定义的状态转换 |
| Explain04–06 | Flowchart / Timeline / Trace Span Waterfall | 产品执行规则、实际事件时间线、已记录跨度 |

不推算费用或 token；字符速率不是 tokens/s。没有实际日志时不补造编译警告；没有进程结束事件时不推定已完成。静态规则图与运行事件图分别注明来源。Infra Plan and Apply 是现有受控操作的计划/执行表达，没有引入基础设施自动部署。

## 可重复交付与验证

`capture_startup_status.py` 使用项目环境读取实际本地配置和后端身份，保存带观测时间的 `startup-observation.json`。不发模型请求、不启动容器、不创建会话或数据库；模型已配置不等于连接已通过，静态导出没有活动会话时显示“未启动”。未配置后端显示不可用；配置了后端但未取得检查回执时显示未检测。`export_delivery.py` 统一生成全部画面、组件图库、SVG 和运行时字符资源；`compass_geometry.py` 保留可编辑的立体几何。导出时需要 Pillow 和字体，CLI 运行时不需要 Pillow。先用项目 Python 捕获状态，再使用具备 Pillow 的 Python 导出：

```text
.venv/Scripts/python.exe docs/design/terminal-ui/capture_startup_status.py
python docs/design/terminal-ui/export_delivery.py
python docs/design/terminal-ui/check_assets.py
python -m unittest tests.test_tui_compass
node docs/design/terminal-ui/check_preview.cjs
```

最后一项需要本机 Edge、Playwright 开发依赖；可通过 `CODEATLAS_DESIGN_NODE_MODULES` 指定包目录。图片默认读取 Windows 字体，可通过 `CODEATLAS_DESIGN_MONO` / `CODEATLAS_DESIGN_CJK` 指定字体。

`asset-check.json` 核对全部 PNG 灰阶、SVG 可解析、两份 GIF 各 80 帧/8000 ms、罗盘区域外逐像素不变，以及 120/80 列和工作流程文字边界。版本 2 资源的每个彩色字符片段必须与同帧纯文本逐字一致，预览起点与实际终端一致。宽窄版各有独立的八张关键帧图。

`tests/test_tui_compass.py` 核对 160 帧 ASCII 尺寸、固定方位与中心、8 秒回环、朝北静态、填充与裁切。实际渲染屏幕测试另核对宽窄版逐字符灰度、仅灰度变化时的重绘、中文草稿与光标焦点，以及首次发送后收起和 `/new` 恢复。

`preview-check.json` 记录浏览器输入在动画中保持内容与焦点，宽度切换保留草稿，暂停朝北，首次发送隐藏欢迎输入，空发送保留欢迎页，工作流程按钮可查看对应画面。两张 browser-proof JPG 来自本轮浏览器。中文 IME 组合态有代码防护，但未实际操作输入法验证。

最终回归为 81 项 TUI 测试全部通过，另有 3 项打包测试通过。`native-compass-check.json` 记录实际 Windows PTY 的 120×40、80×34 两次 CLI 启动：逐字符 24 位灰度、罗盘动画、正常退出及每次一条 stdout 终态记录。检查时仅在子进程清除工具注入的 `NO_COLOR=1`，应用仍尊重用户的无色配置。未发模型请求、启动容器或创建持久化会话；这些启动检查不建立真实模型或后端运行结论。重建 wheel 的 68 个 Python 模块和两份资源均与源码一致，见 `wheel-check.json`。

Figma 官方 MCP 创建会话成功，但只读检查返回 Starter 套餐调用限额，**本轮未同步云端**。仅尝试原授权文件，没有新建文件或其他目标写入；见 [Figma 同步记录](FIGMA_SYNC.md)。所有主屏和组件图库都有 SVG，保留逐字符可编辑文字；GIF 和静态 SVG 不冒充 Figma 动画时间轴。

原平面概念归档 `flat-v1-source.zip` 仅供追溯，不作为本轮实现和验收证据。
