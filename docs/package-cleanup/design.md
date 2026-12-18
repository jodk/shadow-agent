# 包结构整理与历史清理设计

## A. 实施方案

以 [需求](requirements.md) 和当前工作区（含未跟踪文件、既有删除）为准。根部 Python 文件 **20 → 12**：按管理台、宿主运行时、记忆分包，保留真实装配入口 `factory.py` 和 HTTP 宿主 `api.py`。沿用 FastAPI 路由分组、Pydantic 校验和现有 SQLite / LangGraph 实现；难点是保持请求闸、资源所有权及动态导入，不重写业务。`agent/runtime.py` 是图执行器，不是宿主；`request_context.py` 供图、工具和 Harness 共用，均不动。

### 文件清单与写集

`R = src/react_agent/`，花括号按项展开。箭头含移除源文件；直接迁移工作区内容，不从 HEAD 恢复。不留同名根模块、转发壳、星号导出或 `sys.modules` 别名。

| 写集 | 相对路径与职责 |
|---|---|
| F1 | `R/factory.py` 改导入并去重；`README.md`、`docs/runtime-upgrade.md` 更新代码导读、定位链接；新增 `tests/test_package_contract.py` 固定公开导入。仅核对 `pyproject.toml`、`config.example.yaml`、`R/{__init__,__main__,cli,config}.py`、`scripts/agent.sh`、`DEPLOYMENT.md` 和示例，不为分包改配置。 |
| F2 | `R/admin_{models,security,service,store}.py` → `R/admin/{models,security,service,store}.py`；新 `R/admin/{__init__,routes}.py`（包标记不聚合导出）；修改 `R/api.py`、`tests/test_admin_store.py`；新增 `tests/test_admin_api.py`。 |
| F3 | `R/runtime.py` → `R/runtime/manager.py`（`Builder`、`AgentManager` 缓存与装配）、`R/runtime/lifecycle.py`（上下文、定义、注册表、运行实例及释放）和 `R/runtime/__init__.py`（仅显式导出）；`R/capabilities.py` → `R/runtime/capabilities.py`；更新 `tests/test_harness_extensions.py`。 |
| F4 | `R/memory.py` → `R/memory/sqlite.py`（`SQLiteMemory`）和 `R/memory/ranking.py`（`MemoryHit`、`reciprocal_rank_fusion`）；`R/vector_store.py` → `R/memory/vector_store.py`；新 `R/memory/__init__.py` 仅提供上述三个记忆入口。 |
| F5 | `R/long_tasks/{manager,proof,conn_ctx,mcp_client}.py`；复用现有 `R/long_tasks/store.py`，后者只读。 |

**导入方向**：`factory` 和 `admin.service` 分别从 `react_agent.runtime.capabilities`、`react_agent.memory.vector_store` 取能力与向量实现，前者仍在工厂本地绑定构造器，后者仍用 `isolated_catalog`。`runtime/__init__.py` 从 `.manager` 显式导出 `AgentManager/Builder`，从 `.lifecycle` 显式导出 `AgentDefinition/AgentRuntime/CapabilityRegistry/RuntimeContext/close_resources`。`runtime/manager.py` 的 `_default_builder` 内延迟导入 `..factory.build_agent`，类型引用留在 `TYPE_CHECKING`。`runtime.capabilities` 用 `..memory` 和 `..memory.vector_store`；`memory.sqlite` 用 `.ranking`、`.vector_store`、`..model`，两处局部导入改 `..long_tasks.payload`。管理包内部用 `.models/.security/.store`，跨包用 `..config/..skills/..logging_config/..runtime` 等。叶模块不反向导入 `api`。

### HTTP 边界与关键对象

- `api.create_app(agent: Optional[StreamingAgent] = None, config_path: Path | None = None) -> FastAPI` 保留 lifespan、`STATIC_DIR`、`/static`、首页、健康、工具、会话、普通任务、聊天及 `format_sse_event`。初始化唯一 `app.state.runtime_slot` 后调用 `admin.routes.register_admin_routes(app: FastAPI, *, static_dir: Path) -> None`，**再**设置 `app.router.route_class = _RuntimeRoute`。普通路由继续在 `handle` 包住完整 ASGI 响应，保留 `_ChatStream` 和 `aclosing`，断流也释放闸门。嵌入模式保留临时记忆、无 lifespan 调用和注入资源所有权，无生产版本时管理数据返回 403。
- `admin.routes` 注册公开 `GET /admin`（`admin.html`、no-store、不入 schema），再 `include_router(APIRouter(prefix="/api/admin", route_class=_AdminRoute))`（先定义下列四个端点）。迁入 `_confirmed_body`、`_AdminRoute.get_route_handler`；每请求先 `security.authorize(request, slot.current.config, slot.path)`，再处理参数和 JSON；除 PATCH 外使用 `slot.request()`。`admin_response(data: Any, error: AdminError | None = None) -> JSONResponse` 保持 `code/message/requestId/data`、no-store、安全 500；普通路由闸门异常也复用。不得捕获启动时的旧 manager。
- `GET /config` → `slot.project()`；`PATCH /config` 仅 `baseRevision/changes/confirm` → `await slot.apply(body)` 独占，保持忙时 409、过期 412、失败回滚。`GET /tasks` 保留 list 检查及 `conversationId/state` 过滤；`POST /tasks/{task_id}/intervention` 仅 `action/reason/confirm/expectedStateVersion/userId/conversationId`，保留五种动作、非空串、严格整数版本、写入 `confirm is True`。实时读 `app.state.task_manager`，缺失则查询 `[]`、处置 404；处置返回 `None` 为 404，`ValueError` 为 409 `TASK_CONFLICT`，两端继续 `public_payload`。不合并普通 `/api/tasks*` 的状态码或权限。

```mermaid
classDiagram
class RuntimeSlot {
  +Path path
  +int active_requests
  +bool applying
  +__init__(path: Path, state: State)
  +start()
  +request() Iterator
  +project() dict
  +apply(body: dict) dict
  +close()
}
class _Version {
  +AgentRuntime runtime
  +TemporaryDirectory directory
  +int bank
  +Task sync_task
  +__init__(runtime, directory, bank, sync_task=None)
  +close()
}
class AgentRuntime {
  +BuiltAgent built
  +AppConfig config
  +__init__(built, definition, config, registry=None)
  +start(restore_tasks=True)
  +stop()
}
RuntimeSlot "1" *-- "0..1" _Version : 当前发布版
RuntimeSlot --> AgentManager : build_unstarted
_Version *-- AgentRuntime
AgentRuntime --> BuiltAgent
BuiltAgent --> SQLiteMemory
BuiltAgent --> AsyncMCPTaskManager
```

```mermaid
sequenceDiagram
participant A as api / admin.routes
participant S as RuntimeSlot
participant B as AgentManager
participant M as SQLiteMemory
A->>S: 初始化并 start()
S->>B: build_unstarted(path, config, fingerprint, **kwargs)
S->>S: runtime.start() 恢复任务，再 _publish(version)
A->>S: 鉴权后 GET config → project()
A->>S: PATCH config → apply(body)
S->>S: 核版本、暂停旧调度、检查依赖
S->>B: build_unstarted(...) 构造候选
alt 提交成功
 S->>S: 复核、commit_config、start(restore_tasks=False)
 S->>S: 发布、恢复新调度、回收旧版
else 构造或切换失败
 S->>S: 按提交阶段回退，回收候选、恢复旧调度
end
A->>M: POST chat/stream → append_message(user)
A->>M: connected 后 build_context，再流式执行
A->>M: 有完整回答时 append_message(assistant)、add_usage 后发 done
A->>M: GET sessions → list_sessions / get_messages / get_usage
A->>M: DELETE session → delete_session，按需删向量，204
A->>S: 停机 close() 等索引、停止当前版、清临时目录
```

### 删除证据与保留边界

按改造前源码、测试、脚本、文档示例、配置及动态入口核查；行号仅指基线。

| 所属 | 可删项与依据 | 不删部分 |
|---|---|---|
| F2 | `api.py:218–229,262–269` 两处「T05 合并前」探测与回退。唯一生产装配 `AsyncMCPTaskManager` 已有同步 `manager.admin_tasks()` 和 `await manager.intervene(task_id, body)`（`manager.py:396–415`），直接调用；`test_long_task_admin_control.py`、`test_long_task_intervention.py` 覆盖投影与处置。 | 保留内核 `intervention.project_task/intervene`、过滤 WAKEUP、关闭检查与 HTTP 校验。嵌入普通任务替身不是旧管理接口契约。 |
| F2 | `state.built_agent`、`state.capability_sync_task` 全仓各仅 `create_app` 初始化和 `_publish` 写入，无读取；删除两端镜像。 | 真源 `runtime.built`、`_Version.sync_task` 的创建、等待及回收不变；日志读取 `mcp_providers`，测试/路由使用 `task_store/task_manager/wakeup_adapter/memory`。 |
| F1 | `factory.py:283` 第二次 `task_manager.set_tools(...)`：构造已复制相同工具映射，两次之间只注册观察器，不改工具。 | 保留 `set_tools` 方法与无 `connCtx` 的既有任务恢复路径。 |
| F5 | 四个私有名称仅定义、无导出或动态引用：`manager._parse_iso_seconds`（截止判断走 `store._parse_iso`）、`proof._as_int_maybe`（走 `parse_state_version`）、`conn_ctx._now_iso`（连接时间存整数）、`mcp_client._SUPPORTED_TRANSPORTS`（实际走 `_HTTP_TRANSPORTS` 和连接分支）。 | 不删其他模块活跃的 `_now_iso`，不改不透明版本、连接校验和传输默认值。 |
| F5 | `manager.py:63–84` 的 `_iso/_number/_int` 与 `store.py:67–89` 签名、默认值和函数体相同，沿已有依赖从 `.store` 导入；删失用的 datetime 导入。 | 保留运行时 `time.time()` 查找（租约测试会 patch），不动 SQL、幂等键、重放及投递。 |

**假设与存疑**：未文档化的旧 `admin_*`、`capabilities`、`vector_store` 直导入及两项内部 state 镜像不作为外部 API；仓外使用者需迁移，交付时明示。`WatchState.lock_result`、`WakeupState.now` 虽似只写，但状态类型已导出；图初始化与节点输出可被观察，暂不删。保留旧 `model`、MCP 别名、`terminal_callback`、长任务懒导出及插件/Skill 动态入口；不以无静态调用为由删扩展点。

## B. 实施任务与验收

**依赖原样复用**：Python ≥3.10；FastAPI `>=0.110,<1`、Pydantic `>=2.6,<3`、uvicorn `>=0.29,<1`、httpx `>=0.27,<1`、PyYAML `>=6,<7`、LangGraph `>=0.6,<0.7`。可选 mcp `>=1.30,<2`、chromadb `>=1.0,<2`、sentence-transformers `>=3.0,<6`；pytest `>=8,<9`、pytest-asyncio `>=0.23,<1`；setuptools `>=68` + wheel 自动发现 `src` 包，无新增依赖。

| ID | 任务 | 文件（上表独占写集） | 依赖 | 优先级 |
|---|---|---|---|---|
| T01 | 项目基础设施 | F1：配置、入口、依赖核对，工厂接线、公开契约、导读 | 无 | P0，导读 P1 |
| T02 | 管理台分包、路由和接口回归 | F2 | T01 基线 | P0 |
| T03 | 宿主生命周期与能力目录 | F3 | T01 基线 | P0 |
| T04 | 记忆存储与检索分包 | F4 | T01 基线 | P0 |
| T05 | 长任务私有死代码与重复转换清理 | F5 | T01 基线 | P0 |

```mermaid
graph LR
 B[T01 改前基线与路径冻结] --> A[T01 工厂与契约]
 B --> T02 & T03 & T04 & T05
 A & T02 & T03 & T04 & T05 --> V[集成验收]
```

仅基线阻塞；五组按最终路径并行，跨域导入由调用方所在写集负责，合齐再跑集成，不为中间态补壳。

**共享约定与验证**

1. `react_agent.__all__` 顺序保持 `AgentDefinition, AgentManager, AgentRuntime, AppConfig, ReActAgent, RuntimeContext, load_config`。保留 `react_agent.agent.{StreamingAgent,ReActAgent}`、`react_agent.runtime.AgentManager`、`react_agent.memory.SQLiteMemory`、`react_agent.factory.BuiltAgent` 及异步 `build_agent(config, base_dir, *, memory_path=None, capability_vector_store=None, memory_vector_store=None) -> BuiltAgent`、同参 `build_runtime -> AgentRuntime`。插件仍用 `react_agent.harness.{Plugin,PromptSection}`、`react_agent.tools.{Tool,tool}`；保留模块名/文件加载及 `register/PLUGIN/create_plugin` 约定。
2. `tests/test_runtime_lifecycle.py` patch 工厂的 `MCPToolProvider/AsyncMCPTaskManager/SQLiteTaskStore/SQLiteMemory/CapabilityCatalog`，`examples/long_task_demo/demo.py` patch `factory.OpenAICompatibleClient`；必须在工厂实际查找，不搬函数再转发。`tests/test_admin_assembly.py` 依赖 `config.find_spec`、延迟导入 `react_agent.api`、`cli.configure_logging/uvicorn.run`；保持 `proxy_headers=False`。脚本内嵌 Python 直接取 `react_agent.config` 的 `ensure_admin_token/load_admin_config/read_admin_token/check_deployment`，保留 `AGENT_VENV/AGENT_CONFIG` 及 `-m react_agent --config … serve`。
3. 前后同环境执行 `.venv/bin/python -m pytest -q`，对照失败清单，不删跳测试。F2 用临时 YAML、回环同端口 Host/Origin、Bearer 覆盖鉴权先于坏 JSON、配置成功/忙/失败、任务脱敏与冲突、嵌入禁管。核对聊天 `connected → 可选 capability_route → 原始事件 → 有完整回答才 done`、异常 `error`、断流释放；回归旧库读取、租约恢复与重复投递防护。仅用临时配置和数据。
4. 主控单独隔离已复现污染的 `build/lib`；从当前源码干净构建新 wheel，**检查归档**含新包及 `static/*`、`static/vendor/*`，不含旧 `agent.py`、本次迁出的根文件。源码树外、独立环境非 editable 安装，清 `PYTHONPATH`，确认 `__file__` 来自安装目录，再验公开导入、`python -m react_agent --help`、临时配置 `tools/tasks`、`/`、`/admin` 与静态资源。脚本 editable 安装不能替代此项。交付区分实际删除、保留风险与未验范围。
