# 6A 实施进度

依据：[阶段6计划](PHASE6_PLAN.md)。2026-11-19完成终端对话代码与离线回归。当时待补的真实隔离执行已由[6B](PHASE6B_PROGRESS.md)验收；真实模型烟测转入2026-11-20启动的[7A](PHASE7A_PROGRESS.md)，尚无本轮真实模型通过结论。以下保留6A当次回归记录。

## 本轮工作

1. 修复流式输出预算、取消、凭据脱敏和模型错误分类。
2. 对话内接入既有补丁与测试提议、Diff、显式审批及完成报告。
3. 关联聊天与独立操作会话，恢复时核对操作证据，禁止重放副作用。
4. 补专项回归、安装验证和阶段文档。

## 实施决定

- 继续在现有项目内修改；项目没有 Git 仓库，不创建分支或提交。
- 聊天历史保持原有只读会话边界，副作用通过独立 ExecutionGate 会话记录，关联编号在执行前持久化。
- 非 TTY 只预览；TTY 仍须输入完整操作编号。后端检查不为 ready 时，聊天内补丁及测试均不执行。
- 模型适配器与脱敏模块分别实现，主流程在当前会话完成集成；真实模型请求、Docker 安装和镜像拉取不进入默认回归。
- 真实隔离验收单独记录，测试替身通过不能替代 6B 验收。
- 恢复时先封存关联操作的过期审批与中断状态，任何未知结果仍阻止继续；当前工作区由聊天会话最新完整快照核对，早期操作快照不能覆盖后续合法修改。
- 流式输出与落库历史共用脱敏器；敏感工具调用编号使用稳定哈希替代，保持多调用编号区分及结果配对。
- 工具正文在进入下一次模型请求和持久化前处理嵌套 JSON 转义；解析设定总字节、节点和深度预算，超限保守替换，浮点溢出不导致脱敏中断。
- 取消回调贯穿文件读取、操作提议、审批与执行，退出工具上下文后恢复原回调。

## 验证记录

- 以下命令均使用项目 `.venv\Scripts\python.exe`，Python 3.14。
- 专项回归：`python -m unittest tests.test_phase6a_persistence tests.test_chat_controlled tests.test_chat_runtime tests.test_redaction -q`，45 项通过。
- 最终全量回归：`python -m unittest discover -s tests -q`，414 项，413 项通过、0 失败、1 项跳过，耗时 46.559 秒。跳过项为真实 Docker 隔离测试；日志位于 `%TEMP%\codeatlas-6a-continued-regression.log`。
- Python 3.14 警告检查：`python -W error::SyntaxWarning -m compileall -q app tests` 通过，修复 CLI 清理逻辑中的 `finally` 返回警告。
- 依赖检查：`python -m pip check` 通过。
- 离线构建并重装：`python -m pip install --no-index --no-deps --no-build-isolation --force-reinstall .` 通过，生成并安装 `codeatlas-0.5.0` wheel。
- 跨目录执行安装后的 `codeatlas --workspace D:/Files/zou/CodeAtlas --check` 返回 `ok`、退出 0；未配置模型，执行默认禁用。
- 从项目外导入 `.venv\Lib\site-packages` 中安装的包，使用假模型完成首轮聊天与同一会话恢复，轮数为 2，JSONL 顺序与单一终态有效；未发起外部模型请求。
- `--backend-check` 返回 `unavailable/isolation_unavailable`、退出 1，符合当前未配置可信隔离后端的状态。

## 尚待现场验收

- 显式配置真实端点、模型名与仓库外凭据后，验证真实模型流式交互。
- 按 6B 准备可信 Docker 和固定本地镜像，完成真实隔离测试与补丁、审批、测试闭环。
- 本轮没有安装 Docker、拉取镜像、发起收费模型请求或进行宿主执行降级。

知识库记录：[CodeAtlas 阶段6A实施记录](../data/docs/CodeAtlas阶段6A实施记录.md)。
