# Runtime 架构与插件集成

## 运行架构

[FastAPI](../src/react_agent/api.py) 和 [CLI 对话](../src/react_agent/cli.py) 共用一套装配入口。Runtime 管理资源，LangGraph 执行本轮对话，后台调度器独立推进长任务。插件与渐进式能力路由的取舍见 [Harness 对比](harness-comparison.md)。

```mermaid
flowchart LR
  A[API / CLI] --> M[AgentManager] --> F[factory.build_agent]
  F --> B[BuiltAgent / AgentRuntime]
  A --> C[CapabilityRouter] -->|指令与工具白名单| R[Runtime.stream / run]
  B --> R --> G[ReActAgent] --> T[ToolRegistry / ToolPipeline]
  T -->|调用后观察器| W[SQLite WATCH]
  W -->|锁定终态| U[WAKEUP] --> S[原会话 Memory]
```

- **装配与生命周期**：[build_agent()](../src/react_agent/factory.py) 返回 `BuiltAgent`，绑定 [AgentRuntime](../src/react_agent/runtime/lifecycle.py)，保留 `start()`、`close()`、`snapshot()` 和 `built.agent.stream/run`。启动前已绑定工具与 Memory；`start()` 按配置恢复一次未完成任务。`stop()` 拒绝新请求，等待现有流结束，再关闭调度器、MCP Provider、任务库与 Memory。
- **缓存与刷新**：[AgentManager.get()](../src/react_agent/runtime/manager.py) 默认按规范化配置路径和内容指纹复用实例。`await runtime.refresh()` 只更新 `CapabilityRegistry` 的诊断快照，不重读插件或重连 MCP。修改插件文件、连接或存储时，用 `await manager.get(config_path, refresh=True)` 重建；新实例启动成功后才替换并关闭旧实例。`reset/drop/clear` 释放缓存实例。
- **请求与执行**：`RuntimeContext.bind()` 将请求副本绑定到 [request_scope](../src/react_agent/request_context.py)，同时把用户与会话传给长任务观察器。[图节点](../src/react_agent/agent/nodes.py) 在 `prepare` 组装 Prompt 和工具 Schema，随后在 `call_model` 与 `execute_tools` 间循环。模型发起的工具调用经过 [ToolRegistry](../src/react_agent/tools/base.py) 校验，再依次经过前置 Hook、工具中间件与处理函数、后置 Hook、调用后观察器。
- **只读查询**：`GET /health` 读 `health()`，`snapshot()` 提供脱敏能力摘要。任务查询不启动调度；CLI `tasks` 只读 SQLite。参见[生命周期测试](../tests/test_runtime_lifecycle.py)和[只读接口测试](../tests/test_health_api.py)。

## sag-maker 参考与代码定位

参考仓库路径以 `sag-maker/sag-maker-vcagent/src/` 为根。这里借鉴职责划分，不依赖其业务代码，也不由它实现 WATCH/WAKEUP。

| sag-maker 参考点 | 本项目实现与区别 |
|---|---|
| `agents/manager.py` · `AgentManager.get` | [AgentManager](../src/react_agent/runtime/manager.py) 用 `AgentDefinition` 描述实例，按配置缓存完整 Runtime，而非按 Agent 名和 MCP 摘要缓存 Agent。 |
| `agents/context.py` · `AgentRuntimeContext` | [RuntimeContext](../src/react_agent/runtime/lifecycle.py) 用 `from_mapping()`、`child()` 隔离请求变量，Prompt、Hook 和工具读取本次请求的上下文。 |
| `skills/manager.py` · `SkillManager` | [SkillLoader](../src/react_agent/skills.py) 扫描本地目录，[CapabilityCatalog / CapabilityRouter](../src/react_agent/runtime/capabilities.py) 分别负责索引和按请求选取。 |
| `mcp/runtime.py` · `get_mcp_tools` | [MCPToolProvider](../src/react_agent/tools/mcp.py) 每个 Server 管理一个连接生命周期；工厂把适配后的工具交给统一注册表。 |

## 导入路径迁移

`from react_agent.runtime import AgentManager` 和 `from react_agent.memory import SQLiteMemory, MemoryHit, reciprocal_rank_fusion` 仍可用。插件继续从 `react_agent.harness` 和 `react_agent.tools` 导入。若直接引用下列内部模块，请更新导入，旧路径不再转发：

| 旧模块 | 新模块 |
|---|---|
| `react_agent.admin_models` | `react_agent.admin.models` |
| `react_agent.admin_security` | `react_agent.admin.security` |
| `react_agent.admin_service` | `react_agent.admin.service` |
| `react_agent.admin_store` | `react_agent.admin.store` |
| `react_agent.capabilities` | `react_agent.runtime.capabilities` |
| `react_agent.vector_store` | `react_agent.memory.vector_store` |

## 插件实操

先在已安装依赖的项目根目录执行 `source .venv/bin/activate && cd "$(mktemp -d)" && pwd`。在打印的临时目录保存以下两个文件。示例不需要模型、密钥或 MCP 服务。

**`greet.py`**：添加一段 Prompt、一个问候工具和一个只处理该工具的 Hook。Hook 给模型追加提示，不改工具返回值。

```python
from react_agent.harness import Plugin, PromptSection
from react_agent.tools import Tool

async def greet(args: dict) -> str:
    return f"你好，{args['name']}！"

def after_call(event: dict) -> None:
    if event["name"] == "greet" and event["result"].ok:
        event["result"].append_context.append("保留称呼")

schema = {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}
PLUGIN = Plugin(
    name="welcome",
    prompt_sections=[PromptSection("welcome", "问候时使用 greet。", tools=["greet"])],
    tools=[Tool("greet", "按姓名问候", schema, greet)],
    hooks={"tools/post-execute": [after_call]},
)
```

**`demo.yaml`**：`plugin_modules` 指向相对配置文件的路径，`enabled_plugins` 填插件名，`always_tools` 填工具名。只加载可信代码：插件在装配时就会被导入。

```yaml
model: {base_url: "http://127.0.0.1:1/v1", api_key: offline, model: demo}
agent: {vector_enabled: false, always_tools: [greet]}
long_tasks: {enabled: false}
harness:
  plugin_modules: [./greet.py]
  enabled_plugins: [welcome]
```

在同一临时目录执行。`tools` 应列出 `greet: 按姓名问候`；后面的断言分别检查路由、Prompt、返回值和 Hook，成功打印 `你好，小林！ 保留称呼`。

```bash
python -m react_agent --config demo.yaml tools
python - <<'PY'
import asyncio
from pathlib import Path
from react_agent.runtime import AgentManager

async def check() -> None:
    manager = AgentManager()
    try:
        built = (await manager.get(Path("demo.yaml"))).built
        names = set((await built.capability_router.route("你好")).tool_names)
        assert "greet" in names
        assert "问候时使用 greet。" in await built.prompt_composer.acompose(tools=names)
        result = await built.agent.tools.execute("greet", {"name": "小林"}, allowed_names=names)
        assert result.ok and result.value == "你好，小林！"
        assert result.append_context == ["保留称呼"]
        print(result.value, *result.append_context)
    finally:
        await manager.clear()

asyncio.run(check())
PY
```

[插件入口](../src/react_agent/factory.py) 也支持 `create_plugin()` 或 `register(registry)`。`enabled_plugins` 留空时不额外筛选。上例的 `tools=["greet"]` 只控制 Prompt 分段何时显示，不授予工具权限。[HookManager](../src/react_agent/harness.py) 按优先级从高到低、同级按注册顺序执行；瀑布式 Hook 返回 `None` 时沿用当前载荷。

## MCP 与 Skill 的按需加载边界

**注册不等于本轮可调用。** `GET /api/tools` 展示注册表；API 和 CLI 对话先调用 `CapabilityRouter.route()`，再把 `skill_instructions` 和工具白名单分别传给 `additional_instructions`、`allowed_tool_names`。直接使用 `runtime.run/stream` 时，调用方需自行传入路由结果。

- **MCP**：`tools.mcp_servers` 或 `Plugin.mcp_servers` 提供 Server 配置。构建时就连接并列出远端工具，默认名称为 `mcp__<server>__<tool>`。`lazy_tools: true` 只延迟公开真实工具的 Schema：先暴露 `mcp__<server>__load_tools`，用 `{"tools":["查询"]}` 指定远端原名。只有真实加载成功后，本请求后续步骤才能调用选中的工具；缓存不会把权限带到下一请求。见[授权测试](../tests/test_harness_mcp_contracts.py)。
- **Skill**：`skills.directories` 或 `Plugin.skill_directories` 指向可信目录。装配时读取 `skill.yaml`、`SKILL.md` 头部或首行摘要，并导入声明的 `python_module`。延后读取的是说明正文：检索命中或显式 `/名称` 后才读取，按预算注入。`disable-model-invocation: true` 禁止自动选择，显式调用还需允许 `user-invocable`。见[扫描与调用测试](../tests/test_harness_extensions.py)。

## 专利长任务步骤与测试映射

[AsyncMCPTaskManager](../src/react_agent/long_tasks/manager/core.py) 在对话图外驱动 [WATCH 与 WAKEUP](../src/react_agent/long_tasks/graph.py)。原有导入路径和 SQLite 记录可继续使用，详见[重构清单](long-tasks-refactor/implementation.md)。

| 步骤 | 代码与约束 | 回归测试 |
|---|---|---|
| 识别与评分 | [观察器](../src/react_agent/long_tasks/observer.py) 调用 [parse_async_task_submission](../src/react_agent/long_tasks/nominator/submission.py)。自动识别旧协议要求身份与监听工具来自同一业务对象。评分决定返回摘要、保留部分字段或不登记。 | [声明兼容](../tests/test_harness_mcp_contracts.py)、[观察器与装配](../tests/test_long_tasks_integration.py) |
| 捕获连接 | [build_conn_ctx](../src/react_agent/long_tasks/conn_ctx.py) 仅从 Agent 注册信息捕获连接，忽略响应中的凭据。 | [连接来源](../tests/test_long_tasks_kernel.py) |
| 幂等登记 | `register()` 调用 [SQLiteTaskStore.register_once](../src/react_agent/long_tasks/store/sqlite.py)，在 `BEGIN IMMEDIATE` 后按用户、会话和 `dedupKey` 查重写入。 | [并发登记与旧记录](../tests/test_long_task_dedup.py) |
| 恢复与领取 | `restore()` 恢复扫描，`run_once()` 选取到期任务。[仓库](../src/react_agent/long_tasks/store/watch.py) 复核租约持有者、代次与令牌，拒绝迟到结果。 | [租约接管](../tests/test_lease_wakeup.py) |
| WATCH 监听 | [WatchSteps](../src/react_agent/long_tasks/manager/watch.py) 直接调用监听工具，按声明字段[归一化状态](../src/react_agent/long_tasks/state_equiv.py)。[Poll](../src/react_agent/long_tasks/manager/poll.py) 处理令牌、重排与退避。 | [状态字段与取消竞争](../tests/test_lease_wakeup.py) |
| 证据与锁定 | [校验证据](../src/react_agent/long_tasks/proof.py) 后由 [Terminal](../src/react_agent/long_tasks/manager/terminal.py) 请求锁定。SQLite [在同一事务中锁定终态并派生 WAKEUP](../src/react_agent/long_tasks/store/terminal.py)。 | [证据与证明链](../tests/test_long_tasks_kernel.py)、[事务回滚与旧仓库回调](../tests/test_long_task_contracts.py) |
| 投递与确认 | [DeliverySteps](../src/react_agent/long_tasks/manager/delivery.py) 调用 [SessionWakeupAdapter](../src/react_agent/long_tasks/wakeup.py)，按 `wakeupKey` [写回原会话](../src/react_agent/memory/sqlite.py)。[仓库](../src/react_agent/long_tasks/store/wakeup.py) 分开提交 ACK 和 DONE，已 ACK 只补 DONE。 | [崩溃恢复](../tests/test_lease_wakeup.py)、[会话去重](../tests/test_session_delivery.py) |
| 人工处置 | [热更新依赖检查](../src/react_agent/long_tasks/manager/dependencies.py) 与[人工处置](../src/react_agent/long_tasks/intervention.py) 分开。处置复核归属、版本和可用动作，远端操作要求注册路由精确匹配。 | [暂停与恢复](../tests/test_long_task_admin_control.py)、[授权与重投](../tests/test_long_task_intervention.py)、[补偿](../tests/test_long_task_compensation.py) |

`long_tasks.wakeup.invoke_model` 默认 `false`。显式开启后，仅投递适配器用脱敏、限长的终态数据请求解读（`tools=[]`），失败仍保留确定性通知。幂等保证针对会话消息，不保证模型只调用一次。见[解读边界测试](../tests/test_session_delivery.py)和[离线长任务演示](../examples/long_task_demo/README.md)。
