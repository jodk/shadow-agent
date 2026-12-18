# QA 回归报告｜模型密钥引用（2026-12-18）

- **第 1 轮全量测试通过**：286 项通过，0 失败，0 跳过，耗时 17.01 秒。含 Playwright + Chromium 的 `home`、`settings`、`keys`、`chat` 四个场景。未测量代码覆盖率。
- **存储与接口**：旧 `model` 和多预设仅回显完整合法引用。GET/PATCH 不返回展开值；伪造 `keyReference` 不替换密钥、不落 YAML。普通密钥、非法或部分引用及 MCP 凭据保持脱敏。
- **浏览器与校验**：引用可明文编辑，未重填不提交 `api_key`；更换 ID 或地址须重填。显式清除发送 `null`，后端仍拒绝空密钥。浏览器使用离线响应，接口使用真实 ASGI 和临时配置。
- **Send To: NoOne**。无失败或遗留缺陷。唯一警告来自 LangGraph 依赖，提示 `allowed_objects` 默认值未来将变更。
