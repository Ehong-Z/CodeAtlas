# 迁移说明

本项目已确认 CodeAtlas 编码 Agent 方向。阶段0移除旧 Wiki HTTP、网页、个人助手、项目对比、RAG/Embedding 索引和旧启动器，保留知识库数据与历史材料供后续逐项核验。

迁移依据、精确范围和基线快照见 `docs/PHASE0.md`。由于项目没有 Git，`.migration-backups/phase0-20261116/` 提供修改前的源码工程恢复依据。

旧入口（`app.cli.dashboard`、`app.cli.menu`、`app.api.server`、Streamlit 和旧 RAG 脚本）不再兼容。新入口为 `python -m app.cli.codeatlas`。
