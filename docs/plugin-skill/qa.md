# 插件开发指南与技能上传｜QA 报告

## 第 1 轮 · 全量回归

- **Send To: NoOne**。429 项通过，0 失败，0 跳过，耗时 21.48 秒。无阻塞问题，不启动第 2 轮。
- 包含 10 项独立增量用例、7 个 Chromium 场景。未采集代码行覆盖率。
- 唯一警告：LangGraph 导入时提示 `allowed_objects` 默认值将变更（`LangChainPendingDeprecationWarning`），不影响本轮结果。

## 独立补测

[测试文件](../../tests/test_skill_persistence.py) 使用临时项目、真实 FastAPI 生命周期、鉴权 HTTP 请求和能力路由。重启指关闭应用后从同一临时配置创建新的应用与客户端。

| 用例 | 数量 | 结果 |
|---|---:|---|
| `test_preview_apply_restart` | 4 | 无头 `brief.md` 和带 BOM、YAML 头的 `SKILL.md` 预览不改文件或运行快照。确认应用后，落盘七字段、正文换行及末尾空格、重启后的版本和工具清单符合预期。默认、仅用户调用、双方禁用、技能停用四种状态下，分别验证 `/brief 测试` 与普通检索。 |
| `test_patch_revalidates_edited_preview` | 5 | 预览后改成非法名称、空白正文、加入 `python_module` 或 `tools`、把布尔权限改成字符串，均返回 `422 INVALID_CONFIG`，配置字节及运行版本不变。 |
| `test_directory_collision_preserves_old_route_and_allows_retry` | 1 | 与目录技能重名时，候选装配返回 `500 BUILD_FAILED`，未写入新配置；原目录文件、运行实例和 `/brief` 原正文保留，改名后可用同一版本提交，两项共存。 |

## 回归范围与交付边界

- 插件指南：浏览器验证按需展开、收起及草稿保留；后端测试从实际静态页提取示例，离线调用 `greet`，核对 `welcome` 贡献、筛选及停用后保留路径。
- 技能上传：浏览器以接口替身验证取消、重选、非法输入、文本展示、跨页草稿、二次确认与冲突保留；真实 ASGI 测试覆盖鉴权、流量与文件边界、受限 YAML、确认应用、版本冲突及重启。
- 隔离：按 `git ls-files -co --exclude-standard` 去重复制 168 个有效文件，包含新增测试。确认包从临时目录 `src` 导入，不复制真实配置、备份或数据。使用原项目 `.venv/bin/python`（3.12.0），指定 Node Playwright 和 Chromium，清除 `AGENT_CONFIG`、`AGENT_PORT`，禁用字节码与 pytest 缓存，在临时目录运行 `python -B -m pytest -q --tb=short`。
- 本轮验证的是工作区有效文件副本，不是最终提交。暂存清单与差异审查、提交及干净检出复验由主控完成。
