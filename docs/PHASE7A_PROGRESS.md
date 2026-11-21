# 阶段7A实施进度

日期：2026-11-20（Asia/Shanghai）。依据：[阶段7计划](PHASE7_PLAN.md)。

状态：**实施中，尚未完成真实模型验收**。已准备最小故障夹具，并按用户选择新增启动后模型配置入口；优先DeepSeek，可切换四种API协议。保存配置不证明接口已经连通，离线替身不计入4个真实模型成功任务。

## 已实现

| 内容 | 位置 | 行为 |
| --- | --- | --- |
| 启动后模型设置 | `console/src/ModelSettings.tsx`、`modelSettings.ts`、`App.tsx` | 服务商、API协议、推理强度、API Key、接口地址、模型直接显示；无高级设置；支持取消的模型读取 |
| 本机设置API | `app/web/model_settings.py`、`server.py`、`tasks.py` | 同源CSRF校验；原子内存更新；运行中拒绝切换；保存不调用模型 |
| 提供商兼容 | `app/core/config.py`、`app/runtime/model_factory.py`、`model.py`、`responses_model.py`、`native_models.py`与CLI/Web入口 | Chat Completions、Responses、Anthropic Messages、Gemini；文本、流、工具与对应推理状态；默认不发送推理参数 |
| 模型列表 | `app/web/model_discovery.py`、`app/core/model_endpoints.py` | 显式GET模型列表；对应协议认证；有界读取、不跟随重定向；不会生成内容或保存配置 |
| 内存密钥脱敏 | `app/runtime/redaction.py`与Web任务桥接 | 每请求/任务独立ContextVar，跨增量、事件、嵌套JSON和历史消息保护，不修改全局环境 |
| 故障夹具 | `tests/fixtures/phase7_model/` | 计算函数存在确定缺陷，4项真实unittest，CLI/Web各6个场景提示词 |
| 场景准备脚本 | `scripts/prepare_phase7a.py` | 新目录内准备独立Git副本、外置状态、基准哈希、源码清单与未执行台账；不重置旧证据 |

设置字段为`model_endpoint`、`model_protocol`、`model_name`、`model_reasoning_effort`、`api_key`、`clear_api_key`。GET只返回非敏感设置及密钥是否存在、来源，不返回密钥。密钥不进入配置dataclass、任务、事件、SQLite、浏览器存储或证据。关闭表单清空输入，关闭服务清理内存引用；重启后重新填写。

同一规范端点且同一协议时留空可保留已配置密钥；切换地址或协议时清除旧密钥且禁用环境回退。支持HTTPS远程端点和loopback HTTP本地模型；地址可为基础地址或完整调用路径，按协议补齐，不擅自添加版本号。拒绝URL内凭据、查询/片段及不安全路径。字段校验失败不产生半更新；原生协议的已知无效推理组合在保存前通过不联网校验拒绝。

“读取模型”调用`POST /api/model-settings/models`，仅接受地址、协议及凭据字段，沿用同源/CSRF保护，不更新保存状态。一个结果自动填入，多个结果提供下拉且不任意选择；读取期间手动输入不会被迟到响应覆盖。切换地址、协议、密钥、关闭弹窗或任务开始会取消当前读取。列表最多200个条目、响应最多1MiB、请求超时最多15秒，截断时提示；不无限翻页。模型始终可手输；列表仅表示可见模型，不代表已验证当前协议、工具或推理能力。

Responses保存并重放有界的原生输出与加密推理项；Anthropic保留thinking签名，Gemini保留thoughtSignature。`provider_state`仅允许四种已知协议及严格JSON，最大256KiB；会话持久化/恢复保留，显示事件不携带，Chat Completions请求剥除此元数据。离线协议替身通过不等于服务商实测通过。

生产模型请求禁止HTTP重定向，避免将Bearer凭据转发到其他地址；错误映射为`provider_error`，用户应填写供应商最终端点。内存密钥也会从结构化字典键中脱敏。准备脚本在读取前排除私有/历史/隐藏目录和链接路径，隔离继承的全部`GIT_*`环境与全局配置；恢复场景必须把对应取消场景排在前面，实际恢复仍需该场景产生的持久会话。

## 从页面配置并使用

在源码目录启动服务，无需预先把真实密钥写入聊天、项目文件或命令行：

```powershell
Set-Location -LiteralPath 'D:/Files/zou/CodeAtlas'
.\.venv\Scripts\python.exe -m app.web --workspace . --port 8765
```

打开`http://127.0.0.1:8765`，点击“模型设置”，选DeepSeek预设，在本机页面填写API Key并保存；随后手动选择“真实模型”发送任务。保存只更新内存，页面不会自动请求供应商。

DeepSeek预设使用基础地址`https://api.deepseek.com`，保存为`https://api.deepseek.com/chat/completions`；建议模型`deepseek-flash`，推理强度默认不发送。其他服务商优先读取模型或手动填写，字段以账号实际支持为准。此前已按Context7官方文档检索DeepSeek配置，来源：`https://api-docs.deepseek.com/api/create-chat-completion/`、`https://api-docs.deepseek.com/guides/tool_calls/`。

Web内存设置只影响该服务后续请求，不同步到独立CLI进程。CLI继续使用TOML/启动参数及`CODEATLAS_MODEL_API_KEY`运行环境凭据；协议通过`--model-protocol`、`CODEATLAS_MODEL_PROTOCOL`或TOML的`model_protocol`配置；推理强度通过`--model-reasoning-effort`、`CODEATLAS_MODEL_REASONING_EFFORT`或TOML的`model_reasoning_effort`配置。不确定支持情况时选择“默认”。

正式7A任务使用下面的独立夹具，避免将主知识库当作测试输入。补丁和测试仍须用户分别审阅批准，不能由准备脚本代替。

## 生成验收副本

```powershell
.\.venv\Scripts\python.exe .\scripts\prepare_phase7a.py --output .\docs\evidence\phase7-20261120-model
```

输出目录必须不存在；已存在则退出2并保留原文件。脚本只初始化夹具Git，不初始化主项目Git。它创建10个`workspaces/<场景>`及工作区外的`states/<场景>`；12个场景中，恢复场景复用对应取消场景。`source-manifest.json`仅对明确列出的公开源码计算摘要，`model-acceptance.json`初始全部为`not_run`，真实模型请求数为0，用量和费用为`unknown`。本轮另生成`phase7-20261120-model-final`准备副本，先前目录保留；两份台账均不是已验收证据。

从生成台账取`web-direct`的工作区及状态目录启动服务，并沿用本机已审核的Docker配置：

```powershell
.\.venv\Scripts\python.exe -m app.web --workspace .\docs\evidence\phase7-20261120-model\workspaces\web-direct --state-dir .\docs\evidence\phase7-20261120-model\states\web-direct --config .\docs\evidence\phase6b-20261119-real\acceptance-config.toml --port 8765
```

同一工作区只运行一个写入入口，CLI与Web场景使用不同副本。快照与测试参数固定为：

```json
{"paths":["app","tests"],"start_directory":"tests","pattern":"test*.py"}
```

场景预算为8轮模型、16次工具、60秒模型超时、12000字符输出、最多2次修复。CLI实际审批必须在stdin/stdout/stderr均为TTY的会话执行；重定向日志后进入非交互预览，不能算完成真实交互验收。审批逐项输入`approve <operation_id>`，不要自动批准模型提议。

## 首轮模型设置验证与证据（历史记录）

夹具验证：初始4项测试运行，3项失败、退出1；临时修复副本4项通过、退出0，原始模板未改变。新增测试覆盖内存密钥跨所有分割点脱敏、线程隔离、字典键、字段与请求传递、HTTP同源与CSRF、活动任务阻断、端点切换及状态不落密钥。

本轮[验证汇总](evidence/phase7a-20261120-validation/validation-summary.json)：

- 警告视为错误的全量Python回归578项通过，0跳过，其中8项为真实Docker隔离测试。首轮573项的失败日志保留；最终日志为`python-tests-final.log`。
- 前端3项事件测试通过；本轮`build:package`成功，新静态资源已放入`app/web/static`。128个公开Python源文件以警告为错误编译通过。
- [真实Docker前置检查](evidence/phase7a-20261120-validation/docker-preflight.json)的15项探针均为true，`cleanup_confirmed=true`。这些通过不能替代模型驱动的编码任务。
- 应用内浏览器检查桌面1280×800及手机390×844；设置入口可达、Esc关闭并恢复焦点、自定义端点和默认推理参数保存、DeepSeek预设保存均通过。手机文档宽度390，无横向溢出；密码字段为password且autocomplete关闭。保存后仍是演示模式，任务列表为空，真实模型请求0次。

原8765端口已有用户服务，本轮没有停止它。独立夹具页面运行于`http://127.0.0.1:8766`，工作区为首份准备目录的`web-direct`，状态在其工作区外。页面已打开“模型设置”并保留DeepSeek预设，API Key仍未配置；窄屏点击“会话”后进入“模型设置”。这是源码服务，旧服务需重启才会载入新后端。

准备源码摘要分别为`3014bfd16ff5f4c74d9a658255e2334f34a109e2e2456ffe5e14a68a4f646c42`与`7c69894ad8a2737e1fad30a0367155254e4969648309380ed647c72199cd40f9`。归档期间检测到终端模块及其测试存在并行修改，差异已记录在`compilation-current.json`；当前源码未冻结，不能把这些快照当作7D发布身份。正式执行真实模型场景前须重新记录实际源码摘要，并核对相关回归；本轮无真实模型结果可沿用。

## 简化模型设置验证（2026-11-20）

按本轮要求移除高级设置，服务商、API协议、API Key、接口地址、模型及推理强度直接显示。四种协议均有实际适配器；模型列表由用户点击“读取模型”后获取，单个结果自动填入、多个结果下拉选择，失败时仍可手动输入。地址及协议改变时不会沿用其他连接的密钥；默认端口规范化后，同一连接可以保留原密钥。

本轮[验证汇总](evidence/model-settings-20261120/validation-summary.json)：

- Python全量回归运行684项，676项通过、8项跳过，无失败或错误；命令为`.\.venv\Scripts\python.exe -m unittest discover -s tests -q`。跳过项为本轮未启用的真实Docker验收，不能计为本轮容器通过。
- 前端10项测试通过，TypeScript与`build:package`成功，静态页面已打包到`app/web/static`。
- 独立本机替身验证单模型自动填入、多模型选择及保存；保存后仍为演示模式，未创建模型任务。最终页面验证四种协议选项、Gemini推理选项、读取失败后手工填写模型；全部未调用真实供应商。
- 桌面1280×900与手机390×844检查通过；手机文档宽度390，协议下拉位于视口内。截图为[桌面设置](evidence/model-settings-20261120/model-settings-desktop.jpg)及[手机下拉](evidence/model-settings-20261120/model-settings-mobile.jpg)。

测试服务使用8767/8768端口，完成后已停止；原用户服务未停止。本轮真实供应商生成请求0次，四协议离线测试和模型列表替身不能代替下列7A真实验收。使用旧服务时需重启后端并刷新页面，才能载入新的设置页与协议实现。

## 真实验收剩余项

- [ ] CLI直接修复与失败后修复，两个真实模型任务成功。
- [ ] Web直接修复与失败后修复，两个真实模型任务成功。
- [ ] 两入口拒绝、取消及恢复矩阵，旧审批不恢复、无副作用重放。
- [ ] 每个成功任务记录真实补丁、`tests_run >= 1`、15项探针、清理确认及匹配当前快照的完成报告。
- [ ] 归档所有尝试、模型/工具计数、事件和操作编号及脱敏核查；未知用量/费用明确为`unknown`。

本阶段尚无4个真实模型成功任务。实际配置由用户在本机界面完成后，继续按场景执行并保留失败尝试；在此之前7A保持未验收。
