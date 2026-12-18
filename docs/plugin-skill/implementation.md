# 插件开发指南与技能上传｜合流实现记录

依据 [PRD](prd.md) 与 [增量设计](design.md) 审查四组合流结果。**IS_PASS: YES**，未发现阻塞 QA 的接口或行为不一致。

## 本轮清单

| 组别 | 文件与范围 |
|---|---|
| T01 指南与交付 | `src/react_agent/static/plugin-guide.{html,css,js}`、`tests/test_plugin_guide.py`、`README.md`、`.gitignore`；同步 `docs/{admin-design,system_design,sag-maker-comparison}.md` |
| T02 后端 | `src/react_agent/admin/{routes,skill_preview}.py`、`tests/test_{admin_api,skill_preview}.py` |
| T03 前端 | `src/react_agent/static/admin.{js,css}`、`tests/static_admin.test.cjs`、`tests/test_static_admin.py` |
| 存量测试迁移 | 恢复原删除的 12 个测试文件，共 41 个有效用例。相对 HEAD 仅 `tests/test_{api,logging_config,static,vector_store}.py` 有适配，涉及临时配置与生命周期、日志隔离、静态入口及向量模块离线替身。 |

## 端到端核对

- **插件**：同源指南按需展开，复制示例不改变草稿。`./greet.py` 相对启动配置目录解析，导入后才按插件名筛选；`welcome` 贡献工具 `greet`，停用模块后跳过导入并保留路径。
- **预览**：单个 UTF-8 `.md` 限 256 KiB（含 BOM 和头）。`POST /api/admin/skills/preview` 先鉴权、取读闸，再限流读取 2 MiB 以内的 JSON。受限 YAML 仅提取白名单字段，不导入模块、不写盘；成功时将 `data` 的七字段直接追加到 `skills.inline` 草稿，正文只作文本展示。
- **应用**：插件与技能共享完整草稿。二次确认后仅通过 `PATCH /api/admin/config` 提交 `baseRevision`、五组 `changes` 和 `confirm: true`。成功刷新快照；重名或版本冲突不覆盖原配置，保留草稿。允许用户调用且禁止模型调用时，`/brief 测试` 可命中，普通关键词不自动调用。

## 验证与交接

工程师核对了跨层契约、测试迁移及资源清单，管理台、指南和浏览器测试脚本均通过 `node --check`。主控已确认真实 Chromium 连接本地临时服务完成示例复制、技能上传、插件与技能一次应用及重新登录核对；wheel 内 88 份源码与资源逐字节一致，15 项静态资源均返回 HTTP 200，CLI 与长任务 demo 正常。

全量回归交 QA；暂存清单、差异检查及干净检出复验由主控在交付前完成。
