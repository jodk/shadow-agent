# 包整理 QA 回归

**第 1 轮 · Send To: NoOne**。全量 275 通过，0 失败、0 跳过，耗时 17.00 秒。相对基线 268 通过，新增 7 项全部通过；仍只有 1 条 `LangChainPendingDeprecationWarning`（`allowed_objects` 默认值将变更）。无源码问题需转交。

- [公开入口](../../tests/test_package_contract.py)：根导出顺序与对象、Agent 协议、异步工厂签名、插件与记忆入口。
- [管理 API](../../tests/test_admin_api.py)：公开页面与嵌入禁管、鉴权先于 JSON 校验、统一错误响应、流式忙时拒绝与异常后切换、过期版本、候选启动失败恢复、任务过滤与脱敏、处置版本冲突及无管理器行为。

仅用临时配置、令牌与数据库。安装包验收由另一 QA 负责，不计入本报告。

```sh
export NODE_PATH="$HOME/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules" CHROMIUM_PATH="$HOME/Library/Caches/ms-playwright/chrome-mac-arm64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing"
export PYTHONDONTWRITEBYTECODE=1 PYTEST_ADDOPTS='-p no:cacheprovider'
.venv/bin/python -m pytest -q
```
