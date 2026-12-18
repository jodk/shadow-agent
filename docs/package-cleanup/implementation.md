# 包整理实施记录

相对 `src/react_agent/`，根部 Python 文件 20 → 12。见[代码导读](../../README.md#阅读代码与测试)及[导入迁移表](../runtime-upgrade.md#导入路径迁移)。

| 原位置 | 现位置 |
|---|---|
| `admin_{models,security,service,store}.py` | `admin/{models,security,service,store}.py` |
| `api.py` 的管理页面与四个管理接口 | [admin/routes.py](../../src/react_agent/admin/routes.py)；HTTP 宿主仍在 `api.py` |
| `runtime.py` | [runtime/manager.py](../../src/react_agent/runtime/manager.py)（缓存与装配）、[runtime/lifecycle.py](../../src/react_agent/runtime/lifecycle.py)（上下文与生命周期） |
| `capabilities.py` | [runtime/capabilities.py](../../src/react_agent/runtime/capabilities.py) |
| `memory.py` | [memory/sqlite.py](../../src/react_agent/memory/sqlite.py)、[memory/ranking.py](../../src/react_agent/memory/ranking.py) |
| `vector_store.py` | [memory/vector_store.py](../../src/react_agent/memory/vector_store.py) |

**清理**：管理接口直调 `admin_tasks` / `intervene`，删除 T05 回退及无人读取的 `state.built_agent`、`state.capability_sync_task`。工厂构造时已传工具映射，删除重复 `set_tools` 调用。长任务删除无引用的 `manager._parse_iso_seconds`、`proof._as_int_maybe`、`conn_ctx._now_iso`、`mcp_client._SUPPORTED_TRANSPORTS`；`manager` 复用 `store` 的 `_iso/_number/_int`。保留旧 `model`、MCP 别名、插件入口及可观察的图状态字段。

**偏差**：相对初稿，`AgentManager` 和 `Builder` 单独放在 `runtime/manager.py`，`runtime`、`memory` 包入口仅显式导出，已同步[设计](design.md)。

**工程审查 IS_PASS: YES**。跨包导入、公开签名、资源交接及文档定位一致；定向回归 70 项通过，临时 ASGI 验证鉴权、配置切换与失败保留、任务冲突、SSE 顺序和会话落库。未复跑全套或验收 wheel；公开契约与管理 API 专项测试交 QA。
