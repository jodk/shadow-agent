# Agent Harness 重构系统设计

> 项目：`react_agent_harness_refactor`\
> 阶段：软件开发团队 · 架构阶段\
> 输入：`docs/prd.md`、现有 `src/react_agent/`、`tests/`、`pyproject.toml` 与 `README.md`\
> 产出范围：仅定义实现方案、接口、文件分工和任务依赖；本阶段不修改业务源码。

## 1. Implementation Approach

### 1.1 现状判断与核心挑战

当前项目已经完成一次 LangGraph 化重构，并形成了几个必须保留的稳定边界：

- `ReActAgent.stream()` / `run()` 是 API、CLI 和测试共享的公开门面；
- `AgentState`、`AgentNodes`、`build_react_graph()`、`EventBridge` 分别承担状态、节点、拓扑和事件流职责；
- `Tool` / `ToolRegistry` 将 Python、REST、MCP、Skill 工具统一成同一种执行协议；
- `CapabilityCatalog` / `CapabilityRouter` 已支持 Skill 与工具的渐进式能力发现；
- `long_tasks/` 已有专利能力的主要内核：声明解析、任务去重、SQLite 持久化、租约、重启恢复、WATCH/WAKEUP 两个确定性图、状态归一化、证据校验、证明链、连接上下文和唤醒幂等；
- FastAPI 已暴露 `/api/tasks`、详情、取消和终态结果接口，且聊天请求通过 `task_scope` 注入用户/会话上下文。

本次重构的主要难点不是重新实现一个 Agent，而是把已有能力整理成可组合的 Harness 边界，同时补足 PRD 要求的灵活扩展点：

1. 提示词必须从单一字符串升级为可排序、可覆盖、可动态渲染的 PromptSection 集合；
2. 工具执行必须从单一 handler 调用升级为可插拔的前置、执行、后置流水线，并保持现有 `ToolRegistry.execute()` 与长任务观察者兼容；
3. MCP 需要同时支持服务命名空间、按需加载、服务器 instructions、重连和超时；
4. Skill 需要支持目录包与 flat Markdown、frontmatter、模型/用户调用权限和渐进式披露；
5. Hook 需要覆盖 Agent、LLM、Tool 的关键生命周期，并允许请求/结果经过 waterfall 修改；
6. 专利长任务能力必须与 LLM 解耦，任务调度、重试、终态证明和通知不能因为 Harness 扩展而重新依赖模型；
7. 所有新增/修改的 Python 公共类、关键函数和复杂分支都要用清晰中文 docstring 或行内注释说明设计意图。

### 1.2 总体架构

采用“兼容门面 + Harness 组合层 + 领域适配器 + 确定性长任务内核”的分层架构。当前 Harness 保持在 `src/react_agent/harness.py` 单文件中，工程阶段只做增量增强；如果未来拆包，必须保留原导入路径。

```text
┌─────────────────────────────────────────────────────────────┐
│ FastAPI / CLI / SSE                                        │
│ 保持现有路由、事件格式和 ReActAgent 公开调用方式           │
└──────────────────────────┬──────────────────────────────────┘
                           │ 请求上下文
┌──────────────────────────▼──────────────────────────────────┐
│ Harness 组合层：src/react_agent/harness.py                  │
│ PromptComposer · HookManager · ToolPipeline · PluginRegistry │
└───────────────┬───────────────────────┬──────────────────────┘
                │                       │
┌───────────────▼──────────────┐ ┌──────▼─────────────────────┐
│ LangGraph Agent 适配层        │ │ 能力适配层                  │
│ ReActAgent · AgentNodes       │ │ Python/REST · MCP · Skill   │
│ prepare/call/execute/complete │ │ CapabilityRouter            │
└───────────────┬──────────────┘ └──────┬─────────────────────┘
                │ ToolResult             │ 长任务声明
                └──────────────┬────────┘
                               ▼
┌─────────────────────────────────────────────────────────────┐
│ 专利长任务确定性内核                                          │
│ LongTaskToolObserver → AsyncMCPTaskManager → AsyncTaskStore  │
│ WATCH 图 → Proof Chain → 原子终态锁定 → WAKEUP 图            │
└─────────────────────────────────────────────────────────────┘
```

设计原则：

- Agent 节点只依赖 `PromptComposer`、`HookManager`、`ToolRegistry` 等稳定协议，不直接依赖具体 MCP Provider 或任务存储。
- 新能力通过 `PluginRegistry`、`PromptSection`、`ToolMiddleware`、MCP Provider 和 Skill Loader 注册，不在 `nodes.py` 中增加来源分支。
- 长任务调度和 WATCH 不调用模型。会话投递适配器可选用模型解读终态，默认关闭。
- Skill 默认只暴露轻量目录；MCP 默认先暴露轻量工具信息；原始凭据、完整 `_meta` 和完整长任务声明不回流到对话。
- 新增或修改的 Python 公共类、关键函数和复杂分支必须有清晰中文 docstring 或注释，解释设计原因和兼容边界。

### 1.3 技术选型

| 层 | 选型 | 理由 |
|---|---|---|
| Agent 控制流 | 继续使用 LangGraph `StateGraph` | 当前源码和测试已经围绕 LangGraph 图、节点与事件桥构建，保留可读拓扑和兼容性 |
| 数据模型 | Python `dataclass` + Pydantic 配置模型 | 运行时上下文和内部契约适合轻量 dataclass；配置继续沿用 Pydantic 校验 |
| 持久化 | 继续使用 SQLite WAL；保留 `AsyncTaskStore` 抽象 | 满足单机/中等规模和重启恢复，未来可替换关系数据库或键值存储 |
| 异步运行 | `asyncio`、`asyncio.Queue`、`asyncio.wait_for` | 与现有 Agent 流、FastAPI、MCP SDK 和调度器一致 |
| MCP | 当前 MCP Python SDK，兼容现有 streamable HTTP/SSE/stdio | 保留现有 `_meta`、`structuredContent`、环境变量展开和连接注册信息 |
| Skill | Markdown + YAML/frontmatter + 动态工具模块 | 兼容现有 `SKILL.md`/`skill.yaml`/`tools.py`，补足 flat Markdown 和按需披露 |
| 配置扩展 | YAML 中增加 harness/plugin/mcp/skill 字段，代码注册作为最低依赖路径 | 既方便配置集成，也允许测试和嵌入式调用直接注入对象 |
| 测试 | pytest + pytest-asyncio + 全部现有替身 | 新测试不依赖真实模型、外网或真实 MCP Server |

### 1.4 兼容策略

1. `ReActAgent` 继续保留现有构造方式、`stream()` / `run()` 签名和 `AgentEvent` 事件类型；Harness 通过可选对象注入。
2. `PromptComposer` 继续承接 `system_prompt`、`additional_instructions`、变量插值、工具条件、作用域覆盖和追加。
3. `HookManager` 继续支持 `on`、`emit`、`waterfall`；新增生命周期事件不改变旧 Hook 的单参数兼容行为。
4. `ToolRegistry.execute()` 继续返回 `ToolResult`；现有 post-call observer 保持可用，`LongTaskToolObserver` 通过兼容适配接入工具后置阶段。
5. MCP 规范名采用 `mcp__<server>__<tool>`；旧名解析由配置开关控制，默认只向模型暴露规范名。
6. `LoadedSkills.instructions` 等旧属性继续可读，但生产请求只加载命中的 Skill 正文。
7. `BuiltAgent` 保留既有字段，新增 Harness 字段只追加不删除。
8. FastAPI SSE 帧和公开事件顺序不变；Hook 只修改允许修改的 payload 或追加内部诊断。

## 2. File List

以下路径是工程阶段的实现边界。标记为“现有”的文件已有对应能力，工程阶段按本设计增量增强；本架构阶段不修改业务源码。

### 2.1 基础设施与配置

- `pyproject.toml`（现有，补充必要的可选依赖或测试入口）
- `config.example.yaml`（现有，增加 Harness、MCP、Skill、长任务中文配置说明）
- `src/react_agent/config.py`（现有，增加 Harness/Plugin/Prompt/MCP 策略字段）
- `src/react_agent/__init__.py`（现有，保持公共导出兼容）
- `src/react_agent/__main__.py`（现有，保持 CLI 入口兼容）
- `README.md`（现有，补充扩展点和长任务配置说明）

### 2.2 Harness 核心

- `src/react_agent/harness.py`（现有，包含 `PromptSection`、`PromptComposer`、`HookManager`、`ToolMiddleware`、`ToolPipeline`、`Plugin`、`PluginRegistry`；工程阶段在此增量增强）
- `tests/test_harness.py`（现有，基础 Harness 回归）
- `tests/test_harness_prompts.py`（计划，PromptSection/PromptComposer 契约测试）
- `tests/test_harness_hooks.py`（计划，Hook 生命周期、waterfall、阻断和异常策略测试）
- `tests/test_harness_plugins.py`（计划，PluginRegistry 启停、重复注册和装配测试）

### 2.3 Agent、工具、MCP 与 Skill 集成

- `src/react_agent/agent/state.py`（现有，增加可序列化 Prompt snapshot 与扩展诊断字段）
- `src/react_agent/agent/nodes.py`（现有，在 prepare、模型请求和工具执行边界接入 Harness）
- `src/react_agent/agent/runtime.py`（现有，继续作为 `ReActAgent` 兼容门面）
- `src/react_agent/agent/graph.py`（现有，保持 LangGraph 拓扑不变）
- `src/react_agent/tools/base.py`（现有，保留 `Tool`、`ToolResult`、`ToolRegistry`，补充命名空间和 Pipeline 适配）
- `src/react_agent/tools/mcp.py`（现有，增强 namespace、轻量目录、instructions、重连和超时）
- `src/react_agent/tools/rest.py`（现有，保持 REST 工具接入统一 Registry）
- `src/react_agent/skills.py`（现有，保持目录 Skill/flat Markdown/frontmatter/调用权限）
- `src/react_agent/runtime/capabilities.py`（现有，纳入 MCP 目录和 Skill 元数据的渐进式路由）
- `src/react_agent/factory.py`（现有，统一装配 Harness、MCP、Skill、长任务和插件）
- `tests/test_langgraph_agent.py`（现有，扩展 Agent 节点和事件回归）
- `tests/test_harness.py`（现有/增量，ToolPipeline 顺序、阻断、超时、重试和结果替换）
- `tests/test_mcp_harness.py`（计划，MCP namespace、按需加载、instructions、重连和超时）
- `tests/test_skills.py`（现有/增量，flat Markdown、frontmatter、调用权限和按需正文）

### 2.4 专利长任务内核

[长任务包](../src/react_agent/long_tasks/) 的公开导入路径保持不变。下列路径相对该包，详见[文件清单](long-tasks-refactor/implementation.md)与[测试映射](runtime-upgrade.md#专利长任务步骤与测试映射)。

- `observer.py` 观察工具结果并登记任务。`nominator/` 解析声明、构造合同、评分和生成去重键，`conn_ctx.py` 捕获宿主连接。
- `manager/core.py` 管理生命周期、扫描和取消。`graph.py` 绑定 `manager/` 下的 WATCH 与 WAKEUP 节点，`intervention.py` 负责脱敏与人工处置。
- `store/base.py` 定义仓库接口，`store/sqlite.py` 控制事务，`store/{watch,terminal,wakeup}.py` 分别处理租约、终态派生和投递状态。
- `task_rules.py` 共享时间、状态、租约、唤醒键和合同摘要规则。`mcp_client.py` 调用工具，`state_equiv.py` 归一化状态，`proof.py` 验证证据，`wakeup.py` 写回会话。

### 2.5 API、CLI 和诊断

- `src/react_agent/api.py`（现有，保持聊天和 `/api/tasks*` 路由）
- `src/react_agent/cli.py`（现有，保持 chat/serve/tools/tasks；补充 Skill/扩展诊断）
- `tests/test_api.py`（现有/增量，SSE、任务查询、取消和结果接口回归）
- `tests/test_config.py`（现有/增量，兼容旧配置和新增默认值）

## 3. Data Structures and Interfaces

### 3.1 Harness 公共契约

当前实现以 `src/react_agent/harness.py` 中的类为准，工程阶段不应再维护第二套同名抽象。

```python
@dataclass
class PromptSection:
    """一个可排序、可插值、可按工具条件启用的提示词分段。"""
    name: str
    content: Any
    order: int = 0
    scope: str = "global"
    requires_tools: bool = False
    enabled: Any = True
    append: bool = True
    condition: Callable[[Mapping[str, Any]], bool] | None = None
    tools: Iterable[str] | None = None

class PromptComposer:
    def register(self, section: PromptSection) -> None: ...
    def unregister(self, name: str) -> None: ...
    def override(self, name: str, content: Any, *, scope: str = "global") -> "PromptComposer": ...
    def append(self, name: str, content: Any, *, scope: str = "global") -> "PromptComposer": ...
    def compose(self, base_prompt: str, **kwargs: Any) -> str: ...
    async def acompose(self, base_prompt: str, **kwargs: Any) -> str: ...

class HookManager:
    def on(self, event: str, handler: Callable[..., Any], *, priority: int = 0) -> Callable[..., Any]: ...
    async def emit(self, event: str, payload: Any = None) -> list[Any]: ...
    async def waterfall(self, event: str, payload: Any = None) -> Any: ...
    def off(self, event: str, handler: Callable[..., Any]) -> None: ...

@dataclass
class ToolMiddleware:
    name: str = "middleware"
    pre: Callable[..., Any] | None = None
    post: Callable[..., Any] | None = None
    execute: Callable[..., Any] | None = None
    timeout_seconds: float | None = None
    retries: int = 0

class ToolPipeline:
    def register(self, middleware: ToolMiddleware | Callable[..., Any]) -> None: ...
    async def execute(self, tool_or_name: Any, arguments: dict[str, Any] | None = None, handler: Callable[..., Any] | None = None) -> Any: ...

@dataclass
class Plugin:
    name: str
    prompt_sections: list[PromptSection]
    middlewares: list[ToolMiddleware]
    hooks: dict[str, list[Callable[..., Any]]]
    mcp_servers: list[Any]
    skill_directories: list[str]
    long_task_observers: list[Callable[..., Any]]
    enabled: bool = True

class PluginRegistry:
    def register(self, plugin: Plugin | str, **kwargs: Any) -> None: ...
    def enable(self, name: str) -> None: ...
    def disable(self, name: str) -> None: ...
    def install(self, *, prompt: PromptComposer, middleware: ToolPipeline, hooks: HookManager) -> dict[str, list[Any]]: ...
```

工程阶段可在 `harness.py` 中增加轻量 `RuntimeContext`，传递 request/user/conversation、命中 Skill、暴露工具、变量和诊断 metadata；Hook 不直接修改 `AgentState`，而通过 waterfall 返回值修改请求或结果。

最低 Hook 事件集合：`agent/pre-step`、`agent/request`、`llm/stream`、`tools/pre-execute`、`tools/post-execute`、`agent/complete`、`agent/error`。默认 Hook 异常进入诊断并继续主流程；阻断型安全 Hook 必须返回结构化原因。

### 3.2 MCP 与 Skill 契约

```python
class MCPToolProvider:
    async def connect(self) -> list[Tool]: ...
    async def close(self) -> None: ...

class MCPToolProvider:
    """计划作为 MCPToolProvider 的兼容扩展，不要求当前拆新文件。"""
    async def list_lightweight(self) -> list[dict[str, Any]]: ...
    async def load_tools(self, names: list[str] | None = None) -> list[Tool]: ...
    async def server_instructions(self) -> str: ...
    async def reconnect(self, *, attempt: int) -> None: ...

class SkillLoader:
    def load(self) -> LoadedSkills: ...

@dataclass
class LoadedSkill:
    name: str
    description: str
    keywords: list[str]
    instruction_path: Path
    tool_names: list[str]
    when_to_use: str
    metadata: dict[str, Any]
    disable_model_invocation: bool
    user_invocable: bool
```

MCP 工具对模型使用 `mcp__<server>__<tool>` 规范名，保留原始工具名和 `connection_registration`；Skill 启动时只登记元数据，命中或用户显式调用后才读取完整 Markdown。

### 3.3 专利长任务契约

[parse_submission](../src/react_agent/long_tasks/nominator/submission.py) 返回 WATCH 候选字典或 `None`。任务保存 `dedupKey`、`connCtx` 和 `contract`。合同记录身份、监听工具和参数、状态字段、终态定义、策略及证据门槛。`contractHash` 对排除自身后的合同计算。

MCP 错误或不完整的显式声明不登记。缺少新版声明时才尝试旧协议。自动观察要求旧任务身份与监听工具来自同一业务对象，显式解析保留宽松别名。监听参数从声明模板或提交参数复制，再补入身份和版本。

`AsyncTaskStore` 的七个必选方法为 `upsert`、`get`、`list`、`update`、`find_by_dedup_key`、`claim`、`complete`。SQLite 另提供原子终态锁定、WAKEUP 派生和投递租约。旧仓库未实现原子锁定或返回 `None` 时，管理器沿用 `update` 和终态回调。

### 3.4 确定性长任务边界

```text
MCP 提交响应
→ LongTaskToolObserver
→ nominator 解析 → AsyncMCPTaskManager.register()
→ SQLite WATCH 任务
→ AsyncMCPTaskManager 租约调度
→ mcp_client 直接轮询
→ state_equiv 状态归一化
→ 重试 / 动态周期 / 超时
→ proof 证据校验与 proof chain
→ Store 原子终态锁定
→ 唯一 WAKEUP 任务
→ WakeupAdapter 会话幂等写回
```

调度器不调用 LLM，不直接依赖会话消息存储，不读取连接器环境变量；只使用任务记录中已捕获的 Agent 侧 `connCtx` 或明确注入的 fallback tool。

## 4. Program Call Flow

### 4.1 启动、插件装配和恢复

1. API 或 CLI 读取配置并调用 `factory.build_agent()`。
2. 工厂创建 `HookManager`、`ToolPipeline`、`PromptComposer`、`PluginRegistry`，加载插件并调用 `PluginRegistry.install()`。
3. `SkillLoader.load()` 读取 Skill 元数据和附带工具；REST、Python、MCP 工具统一注册到 `ToolRegistry`。
4. `MCPToolProvider.connect()` 建立 MCP 会话并适配远端工具；后续增强 namespace、按需目录、instructions 和重连。
5. 启用长任务时创建 `SQLiteTaskStore`、`SessionWakeupAdapter`、`AsyncMCPTaskManager`、`LongTaskToolObserver`，并注册 post-call observer。
6. 构造 `ReActAgent`，注入 Prompt、Hook 和 ToolRegistry，编译现有 LangGraph。
7. API lifespan 调用 `AsyncMCPTaskManager.restore()`，恢复未终态 WATCH/WAKEUP。

### 4.2 普通请求与 Prompt/Skill/Tool 选择

1. API 读取会话上下文，`CapabilityRouter` 选择命中的 Skill 和工具。
2. `ReActAgent.stream()` 构造初始状态，保留 `additional_instructions` 和 `allowed_tool_names`。
3. `AgentNodes.prepare()` 生成工具 Schema，并调用 `PromptComposer.acompose()`。
4. Prompt 顺序为：基础 system prompt → 插件分段 → MCP instructions → 命中 Skill 正文 → 工具 guidance → additional instructions → persona 后缀。
5. `HookManager.waterfall("agent/pre-step")` 做有限请求标准化；LangGraph 继续执行 `call_model → execute_tools → call_model`。
6. `EventBridge` 继续输出原有 SSE 事件顺序。

### 4.3 工具流水线与长任务登记

1. `AgentNodes.execute_tools()` 调用 `ToolRegistry.execute()`。
2. Registry 检查工具暴露范围，触发 `tools/pre-execute` Hook，并交给 `ToolPipeline` 执行前置、执行、超时和重试中间件。
3. 工具返回 `ToolResult`；MCP 结果保留 `structuredContent` 和 `_meta`。
4. `LongTaskToolObserver` 解析长任务声明，捕获工具对象上的连接注册信息，计算 fixability 和 dedup key。
5. 声明完整时调用 `AsyncMCPTaskManager.register()`；重复登记只返回已有任务。
6. 返回给模型的是脱敏 `SCHEDULED` 摘要，凭据和内部监听细节不进入对话。
7. Registry 执行 post-call observer 和 `tools/post-execute` Hook，节点追加 tool message 后回到模型节点。

### 4.4 WATCH、Proof Chain 与 WAKEUP

1. 调度器扫描到期任务，调用 `AsyncTaskStore.claim()` 申请租约。
2. 获得租约后通过 `long_tasks/mcp_client.py` 直接调用监听工具，不经过模型。
3. `state_equiv.normalize_state()` 归一化状态；未知状态进入非终态确认状态。
4. 非终态更新轮询计数、动态周期、下一次检查时间和退避信息；可重试错误按策略重试。
5. 超时或不可重试错误构造内部证据；外部终态由 `proof.py` 校验证据、版本和 checksum 冲突。
6. 证据合法时生成 proof chain；SQLite 事务原子锁定终态并派生唯一 WAKEUP。
7. WAKEUP 独立领取租约。`SessionWakeupAdapter` 按 `wakeupKey` 去重写回原会话。ACK 与 DONE 分开提交，恢复已 ACK 的任务时只补 DONE。
8. API 任务接口只读取 Store；未终态结果返回 409，终态返回结果、证据、proof chain 和唤醒状态。

完整调用时序见 [`docs/sequence-diagram.mermaid`](./sequence-diagram.mermaid)。

## 5. Anything UNCLEAR

以下事项 PRD 已提出但未完全确定，架构阶段按默认假设设计，工程实现时应在编码前确认或将假设写入配置：

1. **MCP 默认命名策略**：本设计默认内部 canonical name 使用 `mcp__server__tool`，并保留旧名解析开关；是否同时向模型暴露旧名由 `legacy_name_compatibility` 控制，默认只暴露 canonical name。
2. **ERROR 与 FAILED**：内部长期任务状态统一使用 `FAILED`，保留原始外部状态和 `error.code`；API 可以将 `ERROR` 作为外部兼容别名，不新增平行终态。
3. **插件发现**：P0 支持 `build_agent()` 代码注册和 YAML 模块列表；Python entry point 自动发现属于可选实现，不能阻塞核心功能。
4. **Skill 冲突优先级**：同名 Skill 按配置目录顺序、显式 priority、最后修改时间不参与决策；重复名称默认报错，避免提示词来源不确定。
5. **动态周期优先级**：watch 响应中的 `nextPollIntervalSeconds` 只覆盖本次任务的后续周期；若违反全局最小/最大边界则裁剪到配置范围并记录原因。
6. **非轮询监听**：本次只定义 `TaskListener` 抽象和轮询实现；webhook、事件订阅、消息队列适配器列为 P1，不改变 WATCH/WAKEUP 数据模型。
7. **规模目标**：暂按单机 SQLite WAL、中等并发和秒级扫描设计；若需要跨主机高吞吐，应实现新的 `AsyncTaskStore` 与分布式租约，而不是让 Agent 节点直接访问共享数据库。
8. **用户显式 Skill 调用入口**：CLI 支持 `/skill-name`；HTTP API 保持现有聊天请求模型，后续可增加显式字段，不在本次改变 `/api/chat/stream` 请求体。
9. **凭据加密密钥**：继续使用现有 `ASYNC_TASK_CRED_ENC_KEY` 约定；生产环境如果未配置密钥，必须在启动诊断中明确提示并限制跨进程恢复，而不能把凭据写入日志。

## 6. Required Packages

保留现有依赖，并按功能增加以下包；尽量使用标准库，避免为扩展机制引入重量级依赖。

- `langgraph>=0.6,<0.7`：继续承载 Agent 与长任务确定性状态图。
- `pydantic>=2.6,<3`：配置、HTTP 请求和可序列化边界校验。
- `PyYAML>=6,<7`：YAML 配置、Skill manifest 和 REST 工具定义。
- `fastapi>=0.110,<1`：现有 HTTP/SSE 接口。
- `httpx>=0.27,<1`：模型与 REST 调用。
- `uvicorn>=0.29,<1`：服务入口。
- `mcp>=1.0,<2`（可选 extra）：MCP stdio/HTTP/SSE 客户端。
- `chromadb>=1.0,<2`（可选 extra）：已有能力/记忆向量检索。
- `sentence-transformers>=3.0,<6`（可选 extra）：已有中文 embedding。
- `pytest>=8,<9`（dev）：单元和集成测试。
- `pytest-asyncio>=0.23,<1`（dev）：异步测试。

不引入第三方 Hook、插件或工作流框架；Hook、PromptSection、Pipeline 和插件注册由项目内小型协议实现，以保持可读性和中文注释完整性。

## 7. Task List（按依赖排序）

### T01：项目基础设施与兼容配置

- **Task ID**：T01
- **Task Name**：补齐 Harness 基础配置、入口和公共导出
- **Source Files**：
  - `pyproject.toml`
  - `config.example.yaml`
  - `src/react_agent/config.py`
  - `src/react_agent/__init__.py`
  - `src/react_agent/__main__.py`
  - `README.md`
  - `tests/test_config.py`
- **Dependencies**：无
- **Priority**：P0
- **目标**：增加默认兼容的 Harness 配置、插件模块列表、MCP namespace/lazy/retry 字段、Skill 来源策略和中文配置说明；保证旧 YAML、CLI 入口和包导出继续工作。

### T02：Harness 核心编排与 Prompt/Hook/Plugin 协议

- **Task ID**：T02
- **Task Name**：在现有 `harness.py` 中完善 PromptComposer、HookManager、ToolPipeline 与 PluginRegistry
- **Source Files**：
  - `src/react_agent/harness.py`
  - `src/react_agent/config.py`
  - `tests/test_harness.py`
  - `tests/test_harness_prompts.py`
  - `tests/test_harness_hooks.py`
  - `tests/test_harness_plugins.py`
- **Dependencies**：T01
- **Priority**：P0
- **目标**：完成分段排序、动态 callable、变量插值、工具条件、作用域覆盖/追加、Hook 生命周期、阻断策略、Pipeline 中间件和插件启停；无扩展时保持当前行为。未来如拆包，必须保留 `from react_agent.harness import ...` 兼容导出。

### T03：Tool、MCP 与 Skill 渐进式披露集成

- **Task ID**：T03
- **Task Name**：将 Python/REST/MCP/Skill 接入统一工具与能力流水线
- **Source Files**：
  - `src/react_agent/tools/base.py`
  - `src/react_agent/tools/mcp.py`
  - `src/react_agent/tools/rest.py`
  - `src/react_agent/skills.py`
  - `src/react_agent/runtime/capabilities.py`
  - `src/react_agent/factory.py`
  - `tests/test_harness.py`
  - `tests/test_mcp_harness.py`
  - `tests/test_skills.py`
- **Dependencies**：T02
- **Priority**：P0
- **目标**：实现 canonical MCP namespace、轻量目录/按需加载、server instructions、连接失败退避重连和调用超时；保留 `_meta`、`structuredContent`、`connection_registration`；让 Skill 目录和正文按需加载，并保持能力路由兼容。

### T04：专利长任务内核与 Tool 观察器闭环

- **Task ID**：T04
- **Task Name**：完成长任务契约解析、持久化调度、证明链和一次性唤醒
- **Source Files** 见 [§2.4 专利长任务内核](#24-专利长任务内核)和[测试映射](runtime-upgrade.md#专利长任务步骤与测试映射)。
- **Dependencies**：T03
- **Priority**：P0
- **目标**：覆盖 PRD P0-LT-01 至 P0-LT-10；通过 `LongTaskToolObserver` 从 Tool 结果登记任务；保证调度器不依赖 LLM、会话消息表或连接器环境变量；保持旧任务键、旧接口、证据校验和证明链测试兼容。

### T05：Agent 图、工厂、API/CLI 集成与回归验收

- **Task ID**：T05
- **Task Name**：把 Harness 注入现有 LangGraph ReAct 图并完成兼容性验收
- **Source Files**：
  - `src/react_agent/agent/state.py`
  - `src/react_agent/agent/nodes.py`
  - `src/react_agent/agent/runtime.py`
  - `src/react_agent/agent/graph.py`
  - `src/react_agent/factory.py`
  - `src/react_agent/api.py`
  - `src/react_agent/cli.py`
  - `tests/test_langgraph_agent.py`
  - `tests/test_api.py`
  - `tests/test_long_tasks_integration.py`
- **Dependencies**：T02、T03、T04
- **Priority**：P0
- **目标**：在 prepare、模型请求、工具执行和完成边界接入 Harness；保持 `ReActAgent`、`BuiltAgent`、SSE、任务路由、CLI 和事件顺序；补齐中文注释审查并执行全量回归。

## 8. Shared Knowledge

- 所有新增/修改的 Python 公共类、公共方法和关键分支必须有清晰中文 docstring 或注释，注释说明“为什么这样设计”，避免只翻译代码行为。
- 对外工具结果统一使用现有 `ToolResult(ok, value, error)`；Middleware 不得直接抛出业务异常穿透 Agent 主循环。
- Agent API 返回和 SSE 事件继续保持现有形状；新增 metadata 只能追加可选字段。
- Prompt 组装顺序固定为：基础安全段 → 插件全局段 → MCP instructions → 命中的 Skill 段 → 工具 guidance → 本轮额外指令 → persona 后缀；同名覆盖必须可追踪。
- 所有日期时间统一使用 UTC；任务中的 `nextCheckAt`、租约和超时使用 epoch seconds，持久化的展示时间使用 ISO 8601。
- 长任务 `WATCH` 和 `WAKEUP` 是不同 kind；WATCH 负责外部状态推进，WAKEUP 负责主机投递，二者都必须持久化并分别租约。
- 长任务调度器不调用模型，不读取会话消息表，不读取连接器环境变量；它只能使用任务记录中的 `connCtx` 或兼容注入的 fallback tool。
- 任何外部未知状态都归一化为非终态 `PENDING_CONFIRMATION`，不能因为字段缺失把任务误判为成功。
- 终态通知只能由成功执行原子终态锁定的实例派生；`wakeupKey` 是通知幂等主键，重复投递必须视为已确认或被安全抑制。
- 任务 dedup key、proof chain、wakeup key 和 Skill 名称都要有稳定规范化规则；不要使用 Python `hash()` 作为跨进程持久化标识。
- 日志只记录工具名、任务 ID 摘要、状态、计数和耗时；不记录 API Key、Authorization、完整提示词、用户消息、原始 `_meta` 或连接头值。
- 测试替身优先注入 `ChatModel`、`Tool`、`MCPToolProvider`、`WakeupAdapter` 和 `AsyncTaskStore`，不得依赖真实模型、外部网络或真实 MCP 服务。
- 保持现有 `BuiltAgent` 字段：`agent`、`providers`、`skills`、`capability_catalog`、`capability_router`、`long_tasks_config`、`task_store`、`task_manager`、`wakeup_adapter`；新增字段只能向后兼容地追加。

## 9. Task Dependency Graph

```mermaid
graph TD
    T01[T01 基础设施与兼容配置]
    T02[T02 Harness 核心：Prompt / Hook / Plugin]
    T03[T03 Tool Pipeline / MCP / Skill]
    T04[T04 专利长任务内核]
    T05[T05 Agent 图与 API/CLI 集成]

    T01 --> T02
    T02 --> T03
    T03 --> T04
    T02 --> T05
    T03 --> T05
    T04 --> T05
```

T02、T03、T04 的内部实现可以在各自任务内按模块并行，但每个任务对外只提交一个完整、可测试的模块边界；T05 等所有依赖完成后再进行 Agent 装配和全量回归。
