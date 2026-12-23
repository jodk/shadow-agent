# 普通 Agent LangGraph Checkpoint 设计

## 0. 设计目标与范围

本设计为普通 Agent 的 ReAct 与 Plan-and-Execute 图加入 LangGraph checkpoint，支持以下恢复场景。

- 进程在模型调用、工具调用或计划执行中断后，恢复到最近一次已提交的图状态
- 同一聊天会话按显式恢复请求继续执行
- 新用户消息始终创建新的逻辑运行，不会自动继承上一轮未完成图状态
- ReAct 与 Plan-and-Execute 继续由用户消息意图决定，配置只保留执行上限和基础参数
- 工具权限、审批上下文和运行时依赖在恢复请求中重新绑定
- 普通聊天图与现有长任务 WATCH / WAKEUP 状态机保持清晰边界

本阶段只输出架构设计，不修改 `src` 和 `tests`。

## 1. 当前代码入口与问题定位

### 1.1 请求入口

| 层次 | 文件 | 当前职责 | checkpoint 改造关注点 |
|---|---|---|---|
| HTTP 请求模型与 SSE | `src/react_agent/api.py` | 接收 `session_id`、`message`、`permission_mode`，转发聊天事件 | 增加显式 `execution_mode` 与恢复 token，保持默认新消息 |
| 聊天用例编排 | `src/react_agent/chat/service.py` | 写入用户消息、检索上下文、路由能力、绑定运行时上下文、保存助手结果 | 创建逻辑运行、生成 checkpoint 身份、恢复前鉴权、避免重复追加输入 |
| 统一运行时 | `src/react_agent/runtime/lifecycle.py` | 绑定 `RuntimeContext`，管理 Runtime 生命周期和流式执行 | 托管 checkpoint store 生命周期，并在恢复时重新绑定上下文 |
| Agent 引擎 | `src/react_agent/agent/engine.py` | 构造初始 `AgentState`，选择图，运行 `graph.ainvoke()`，转发事件 | 接收新消息或恢复参数，向图传递 `thread_id`、`checkpoint_ns`、`checkpoint_id` |
| 图拓扑 | `src/react_agent/agent/graph.py` | 构建 ReAct 与 Plan-and-Execute 两张 StateGraph | 两张图共用 checkpoint saver，编译时注入 checkpointer |
| checkpoint 初始封装 | `src/react_agent/agent/checkpoint.py` | 已有一个未跟踪的 `AgentCheckpointStore`，负责创建 `AsyncSqliteSaver` 和关闭连接 | 只覆盖 saver 生命周期，尚未接入图编译、运行身份、恢复 token、运行索引或工具幂等 |
| 状态契约 | `src/react_agent/agent/state.py` | 定义 LangGraph 节点状态 | 保持基础类型可序列化，补充恢复和工具执行所需字段 |
| 节点实现 | `src/react_agent/agent/nodes.py` | 执行 prepare、模型、工具、计划和汇总节点 | 工具调用前后接入执行 ledger，审批等待改为可恢复边界 |
| 权限上下文 | `src/react_agent/permissions.py`、`src/react_agent/request_context.py` | 管理 `full_access`、`ask_for_approval` 与请求上下文 | checkpoint 不保存 Future 和事件桥，恢复时重新绑定并采用更严格权限 |
| 工具执行 | `src/react_agent/tools/base.py` | 检查白名单、发起审批、执行工具和长任务观察器 | 引入幂等键与执行 ledger，防止副作用工具重复执行 |
| 普通聊天记忆 | `src/react_agent/memory/sqlite.py` | 保存会话消息和 token 统计 | 继续保存对话历史，不替代图 checkpoint |
| 长任务状态 | `src/react_agent/long_tasks/store/`、`src/react_agent/long_tasks/manager/` | 保存 WATCH / WAKEUP、租约、版本、终态和通知 | 继续作为长任务的唯一恢复状态机，不交给普通图 checkpoint |
| 应用装配 | `src/react_agent/factory.py` | 创建模型、工具、记忆、长任务和 Runtime | 创建独立 checkpoint store，并在装配失败时回收连接 |

### 1.2 当前实现的关键缺口

两张普通图当前都以 `graph.compile()` 编译，没有传入 `checkpointer`。工作区中虽然已有一个未跟踪的 `src/react_agent/agent/checkpoint.py`，它目前只封装 `AsyncSqliteSaver` 的连接创建、`setup()` 和关闭，没有接入 `AgentEngine`、`factory.py` 或 Runtime，也没有定义会话身份和恢复协议。实现阶段应把它的生命周期能力并入目标 checkpoint 模块，完成后清理这个临时位置，避免形成两套 checkpoint 入口。

`AgentEngine._build_initial_state()` 每次请求重新创建状态，图运行中断后无法从节点边界继续。

`ChatService` 当前先写入用户消息，再重新构造上下文并调用 Runtime。这个流程适合普通新消息，但不能表达恢复请求，也不能区分上一轮的未完成状态与当前新输入。当前 `ApprovalManager` 只保存进程内 Future。进程重启后，等待审批无法自动恢复。

## 2. Implementation Approach

### 2.1 总体方案

采用一个独立的 `AgentCheckpointManager` 作为普通 Agent 图的持久化门面。它内部持有一个进程级 `AsyncSqliteSaver`，向两个图提供相同的 checkpointer。每个逻辑运行拥有独立的 `checkpoint_ns`，每个聊天会话拥有稳定的 `thread_id`。

运行身份由三层组成。

- `thread_id` 表示用户和会话的安全隔离边界
- `checkpoint_ns` 表示同一会话中的一次逻辑图运行
- `checkpoint_id` 表示该逻辑运行中的 LangGraph 具体状态版本

推荐配置如下。

```text
thread_id      = agent:v2:session:{sha256(user_id + session_id)}
checkpoint_ns  = run:{uuid4().hex}
checkpoint_id  = LangGraph 自动生成的 checkpoint id
```

原始 `user_id` 和 `session_id` 不直接写入 `thread_id`。用户和会话的明文标识只放在受控的运行索引中，或者使用不可逆摘要。checkpoint metadata 中仅保存审计所需的非敏感标识和摘要。

`checkpoint_ns` 使用 LangGraph 的配置项，不把每一轮消息堆叠到同一 namespace。这样同一会话可以保留多个可恢复运行，同时新消息不会从上一轮的最新 checkpoint 自动开始。

### 2.2 两种执行模式

API 默认使用 `new_message`。只有请求明确携带 `resume_token` 或等价的恢复参数时才使用 `resume`。

#### 新消息模式

1. `ChatService` 获取会话锁
2. 创建新的 `request_id`、`run_id` 和 `checkpoint_ns`
3. 以最新完成的聊天记忆构造上下文
4. 把本轮用户消息只追加到上下文末尾一次
5. 由 `infer_strategy()` 根据本轮用户消息意图选择 `react` 或 `plan-and-execute`
6. 创建新的初始 `AgentState`
7. 使用新的 namespace 调用图，配置中不带 `checkpoint_id`
8. 图在每个超级步后由 checkpointer 保存状态

新消息不会读取同一会话中上一轮的未完成 checkpoint。上一轮状态只通过显式恢复入口访问。

#### 断点恢复模式

1. 请求携带不透明 `resume_token`
2. `CheckpointIdentity` 解码并校验 token 的签名、用户范围、会话范围、`thread_id`、`checkpoint_ns` 和 `checkpoint_id`
3. `AgentCheckpointManager` 读取指定 checkpoint，并检查运行状态、图版本和策略
4. 恢复请求重新构造 `RuntimeContext`、工具白名单、权限模式和事件桥
5. 不追加原始用户消息，不重新执行 capability route，不根据恢复请求重新推断策略
6. 根据 checkpoint metadata 中的策略选择对应图
7. 使用同一 `thread_id`、`checkpoint_ns` 和指定 `checkpoint_id` 调用图
8. 图从该 checkpoint 的后继节点继续执行，后续状态生成新的 `checkpoint_id`

恢复 token 必须携带精确 checkpoint 定位。服务端可以提供“恢复最新未完成运行”的便捷 API，但该 API 仍需先从运行索引选择一个明确的 namespace 和 checkpoint，再进入上述恢复流程。

### 2.3 图编译与生命周期

`AgentEngine` 继续持有共享的 `AgentNodes`、模型和工具注册表。设计不引入独立的 `PlanAndExecuteAgent` 类。ReAct 与 Plan-and-Execute 保持为同一引擎中的两张状态图，策略来自用户意图路由。

两个 graph builder 接收同一个 `AgentCheckpointManager` 提供的 checkpointer。

```python
react_graph = build_react_graph(nodes, checkpointer=checkpoint_manager.saver)
plan_graph = build_plan_and_execute_graph(nodes, checkpointer=checkpoint_manager.saver)
```

实际实现时可由 `AgentGraphFactory` 统一编译，避免两个 builder 的配置漂移。`StateGraph.compile(checkpointer=...)` 只在 Runtime 装配阶段执行一次。

现有异步流式引擎继续使用 `graph.ainvoke()` 和事件桥。checkpoint saver 的连接由应用生命周期创建和关闭。推荐使用 `AsyncSqliteSaver`，因为当前图执行是异步的，避免在事件循环中用同步 SQLite saver 阻塞请求。

### 2.4 SQLite checkpoint 选型

当前环境已经提供 `langgraph.checkpoint.sqlite.aio.AsyncSqliteSaver`，但项目依赖中还没有 `aiosqlite`。建议新增以下依赖。

```text
aiosqlite
```

使用独立文件，例如 `./data/checkpoints.db`，不要和 `memory.db`、`long_tasks.db` 共用连接或表空间。独立文件的理由如下。

- checkpoint 的写入频率和事务边界与聊天记忆不同
- 普通图状态可能包含工具结果和计划过程，保留策略不同于对话历史
- 长任务数据库需要自己的事务、租约和终态语义
- 独立文件可以单独备份、清理和设置访问权限

启动时创建单个长生命周期 `aiosqlite.Connection` 和 `AsyncSqliteSaver`，调用异步 `setup()` 初始化 `checkpoints`、`writes` 表。连接使用 WAL、合理的 `busy_timeout` 和应用级单写队列。停机时在关闭模型、MCP 和长任务调度器之前停止接收新图运行，等待在途图任务处理完或被标记为中断，再关闭 saver 连接。

`AsyncSqliteSaver` 的 checkpoint 表和 writes 表由 LangGraph 管理。项目侧增加运行索引、工具执行 ledger 和可恢复审批表，避免把业务查询、权限校验和副作用防重逻辑塞进 LangGraph 内部表。

推荐的项目侧表如下。

```sql
agent_runs(
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL,
    run_id TEXT NOT NULL,
    user_scope TEXT NOT NULL,
    session_scope TEXT NOT NULL,
    strategy TEXT NOT NULL,
    graph_version TEXT NOT NULL,
    status TEXT NOT NULL,
    last_checkpoint_id TEXT,
    input_message_id TEXT,
    permission_mode_snapshot TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    completed_at REAL,
    PRIMARY KEY(thread_id, checkpoint_ns),
    UNIQUE(run_id)
)
```

`agent_runs` 用于列出未完成运行、核验会话归属和判断是否允许恢复。`checkpoints` 仍由 LangGraph saver 管理，不由应用重复维护一份状态快照。

### 2.5 checkpoint 保存内容

LangGraph 会在节点超级步完成时保存图状态。普通 Agent 的 checkpoint 需要覆盖以下可序列化业务数据。

| 状态类别 | 字段 | 用途 |
|---|---|---|
| 输入与提示 | `messages`、`additional_instructions`、`system_prompt` | 恢复本轮上下文和提示组成 |
| 能力边界 | `allowed_tool_names`、`tool_definitions` | 保持本轮工具暴露范围和模型 Schema |
| 图选择 | `strategy`、`max_steps`、`max_plan_steps` | 选择正确图并保持预算 |
| 对话展开 | `conversation` | 恢复已经组装好的模型输入，避免重新检索改变语义 |
| 执行进度 | `step`、`usage`、`status`、`error` | 继续执行并展示运行状态 |
| 工具控制流 | `pending_tool_calls`、工具调用 ID、调用参数摘要 | 恢复尚未完成的工具分支和执行 ledger 关联 |
| ReAct 输出 | `last_assistant_content`、`final_answer` | 恢复最终节点和已生成文本状态 |
| 计划执行 | `plan`、`plan_index`、`plan_results`、`planning_phase` | 从规划或第 N 个计划步骤继续 |
| 长任务关联 | `task_id`、长任务声明引用 | 关联现有长任务记录，不接管其状态机 |

checkpoint 不保存以下对象。

- 模型客户端、工具处理函数、ToolRegistry 和插件实例
- MCP session、连接池、连接凭据和原始 `connCtx`
- `EventBridge`、`asyncio.Queue`、`asyncio.Future` 和任务对象
- `ApprovalManager` 内存记录和审批 Future
- 未经脱敏的密钥、请求头、认证 token
- 不能安全序列化或跨进程复用的第三方客户端对象

`permission_mode` 可以作为 metadata 快照保存，用于审计和恢复校验。实际工具执行必须使用恢复请求重新绑定的 `RuntimeContext`。checkpoint 中的权限快照不能授予额外权限。

聊天消息仍由 `SQLiteMemory` 保存。checkpoint 中保存的是恢复图所需的状态，不替代聊天历史。运行完成后，最终助手消息由 `ChatService` 按输入消息 ID 和运行 ID 幂等写入记忆。

### 2.6 checkpoint_id 与恢复 token

LangGraph 自动生成 `checkpoint_id`，应用不伪造或重写它。应用保存最新 checkpoint id 到 `agent_runs.last_checkpoint_id`，用于查询和审计。

以下标识有明确分工。

| 标识 | 生命周期 | 用途 |
|---|---|---|
| `request_id` | 一次 HTTP 或内部请求 | 日志关联和事件追踪 |
| `input_message_id` | 一条用户输入 | 防止重复追加用户消息 |
| `run_id` | 一次逻辑图运行 | 运行索引和幂等边界 |
| `thread_id` | 用户会话范围 | LangGraph 线程隔离 |
| `checkpoint_ns` | 一次逻辑图运行 | 同一会话中的运行隔离 |
| `checkpoint_id` | 一个图状态版本 | 精确断点定位 |
| `resume_token` | 对外恢复凭证 | 携带并保护恢复所需定位信息 |

推荐 `resume_token` 采用签名的不透明编码，载荷包含 `run_id`、`thread_id`、`checkpoint_ns`、`checkpoint_id`、用户范围摘要、过期时间和 token 版本。服务端仍需查询 `agent_runs`，不能只依赖 token 中的字段。

### 2.7 如何保证断点续跑

断点续跑依赖四个条件。

1. 图以 checkpointer 编译，节点之间的超级步自动提交状态
2. 恢复请求提供明确的 `thread_id`、`checkpoint_ns` 和 `checkpoint_id`
3. 恢复前校验用户、会话、图版本、策略和权限上下文
4. 有副作用的工具由 execution ledger 和外部幂等键保护

运行中发生进程崩溃时，最近一个已经提交的 checkpoint 仍在 SQLite 中。正在执行的节点可能没有形成新的 checkpoint，因此恢复会从该节点开始重新进入。这个行为是节点边界恢复，不承诺任意 Python 语句级别恢复。

客户端断流时，当前引擎会取消后台图任务。改造后需要在取消路径记录 `interrupted`，保留已提交 checkpoint，并向客户端返回恢复 token。若运行需要在客户端断开后继续执行，应由独立后台任务持有运行，而不是依赖 SSE 连接继续存在。普通聊天默认保留断点供用户显式恢复。

### 2.8 工具副作用和权限上下文

checkpoint 只保证控制流状态持久化，无法单独保证外部工具 exactly-once。工具执行必须声明副作用级别。

| 工具类型 | 恢复策略 |
|---|---|
| 只读查询 | 可以按调用 ID 重试，结果仍需记录 |
| 本地可幂等写入 | 使用稳定 idempotency key，成功结果写入 ledger |
| 外部写入、删除、部署 | 执行前预留 ledger，优先使用外部幂等键或查询接口 |
| 状态未知的调用 | 查询外部状态，无法确认时安全失败并要求人工处理 |
| 长任务登记 | 使用现有 dedup key，通过 `SQLiteTaskStore.register_once()` 保证登记幂等 |

推荐 ledger 键为 `thread_id + checkpoint_ns + tool_call_id`。同时保存 canonical 参数摘要，防止模型在恢复后生成相同名称但不同参数的调用被错误复用。状态包括 `prepared`、`awaiting_approval`、`running`、`succeeded`、`failed` 和 `unknown`。

恢复工具节点前先查询 ledger。

- `succeeded` 直接回填原结果，不再次调用外部工具
- `failed` 根据工具策略决定重试或返回失败
- `running` 需要查询执行状态或等待租约过期
- `unknown` 不自动重放有副作用调用
- 没有记录的调用才进入权限检查和真实执行

恢复请求重新绑定以下权限上下文。

- 当前用户和会话
- 当前 `permission_mode`
- 当前 capability route 生成的工具白名单，或 checkpoint 中保存的白名单与当前目录交集
- 当前事件桥和审批准入通道
- 当前工具注册表和 MCP 连接

恢复时不允许通过 token 提升权限。若 checkpoint 快照是 `ask_for_approval`，当前请求使用 `full_access` 时仍需根据安全策略记录一次权限变化并执行最严格校验。建议默认采用 checkpoint 快照和当前请求两者中更严格的模式。

当前 `ApprovalManager` 使用进程内 Future。要支持服务重启后的安全恢复，应把审批记录持久化，并把图节点的等待边界改为可恢复的 LangGraph interrupt 或等价的显式暂停状态。

- 写入 `approval_id`、`tool_call_id`、参数摘要、用户范围和过期时间
- 发送 `approval_required` 事件后暂停图
- 服务重启后保留 `pending`，绝不自动批准
- 用户批准后以同一恢复 token 继续图
- 用户拒绝、过期或权限失效后写入终止结果

### 2.9 普通聊天与长任务边界

普通 Agent checkpoint 负责短时图控制流。现有长任务数据库继续负责 WATCH / WAKEUP 的持久化调度、租约、轮询、终态锁和唤醒幂等。

普通图可以在状态中保存 `task_id`、`conversation_id` 和长任务结果引用。它不保存 WATCH 租约、轮询游标、MCP 连接上下文或 WAKEUP 调度状态。长任务工具返回声明后，工具观察器通过现有 `SQLiteTaskStore.register_once()` 登记任务。后续状态变化由长任务调度器处理，不通过恢复普通图来轮询。

长任务完成后，现有 WAKEUP 投递器按 `wakeupKey` 幂等写回会话。若产品需要让模型基于结果继续生成新回答，应创建一条新的用户或系统事件驱动运行，使用新的 `checkpoint_ns`。不把 WATCH 的恢复过程伪装成普通聊天 resume。

## 3. Data Structures and Interfaces

### 3.1 请求接口

```python
class ChatRequest(BaseModel):
    session_id: str
    message: str = ""
    permission_mode: PermissionMode | None = None
    execution_mode: Literal["new_message", "resume"] = "new_message"
    resume_token: str | None = None
```

约束如下。

- `new_message` 必须有非空 `message`，不能携带恢复 token
- `resume` 必须有有效 `resume_token`，`message` 为空或被忽略
- 未提供 `execution_mode` 时默认 `new_message`
- 恢复请求的会话必须与 token 绑定的会话一致

### 3.2 引擎接口

```python
@dataclass(frozen=True)
class CheckpointIdentity:
    thread_id: str
    checkpoint_ns: str
    checkpoint_id: str | None
    run_id: str
    user_scope: str
    session_scope: str

@dataclass(frozen=True)
class ExecutionRequest:
    mode: Literal["new_message", "resume"]
    request_id: str
    identity: CheckpointIdentity
    strategy: Literal["react", "plan-and-execute"] | None
    message: str | None
    permission_mode: PermissionMode

class AgentCheckpointManager:
    async def start(self) -> None: ...
    async def close(self) -> None: ...
    def new_identity(self, user_id: str, session_id: str, request_id: str) -> CheckpointIdentity: ...
    async def decode_resume_token(self, token: str, user_id: str, session_id: str) -> CheckpointIdentity: ...
    async def get_state(self, identity: CheckpointIdentity) -> Any: ...
    async def register_run(self, identity: CheckpointIdentity, metadata: dict[str, Any]) -> None: ...
    async def mark_interrupted(self, identity: CheckpointIdentity, checkpoint_id: str | None) -> None: ...
    async def mark_completed(self, identity: CheckpointIdentity, checkpoint_id: str) -> None: ...
    async def delete_thread(self, thread_id: str) -> None: ...
```

`AgentEngine` 的建议接口如下。

```python
async def stream(
    self,
    messages: list[dict[str, Any]] | None,
    *,
    execution: ExecutionRequest,
    context: RuntimeContext,
    additional_instructions: str = "",
    allowed_tool_names: set[str] | None = None,
) -> AsyncIterator[AgentEvent]: ...
```

`AgentEngine` 根据 `execution.mode` 选择初始输入或恢复配置。新消息模式调用 `infer_strategy(messages)`。恢复模式从 checkpoint metadata 和已保存 state 读取策略。

### 3.3 checkpoint 配置

传给 LangGraph 的核心配置建议如下。

```python
config = {
    "configurable": {
        "thread_id": identity.thread_id,
        "checkpoint_ns": identity.checkpoint_ns,
        **(
            {"checkpoint_id": identity.checkpoint_id}
            if identity.checkpoint_id
            else {}
        ),
        EVENT_EMITTER_CONFIG_KEY: bridge,
    },
    "metadata": {
        "run_id": identity.run_id,
        "graph_version": GRAPH_VERSION,
        "strategy": strategy,
        "request_id": request_id,
        "permission_mode": permission_mode.value,
    },
    "recursion_limit": calculated_limit,
}
```

metadata 只放可审计的短字段和摘要。原始参数、密钥和连接上下文不进入 metadata。

### 3.4 状态扩展建议

当前 `AgentState` 已经大部分满足 checkpoint 序列化要求。建议补充以下字段，保持全部为 JSON 友好的基础类型。

```python
run_id: str
input_message_id: str
checkpoint_status: str
graph_version: str
tool_execution_refs: list[dict[str, Any]]
approval_ref: dict[str, Any] | None
```

`checkpoint_status` 表示图内状态，`agent_runs.status` 表示运行索引状态。两者需要在节点完成、异常、取消和最终输出时同步更新。

### 3.5 运行索引与工具 ledger

```python
class RunIndex:
    async def create(...) -> None: ...
    async def get(...) -> dict[str, Any] | None: ...
    async def update_checkpoint(...) -> None: ...
    async def list_resumable(...) -> list[dict[str, Any]]: ...

class ToolExecutionLedger:
    async def reserve(...) -> LedgerEntry: ...
    async def get(...) -> LedgerEntry | None: ...
    async def mark_running(...) -> None: ...
    async def mark_succeeded(..., result: Any) -> None: ...
    async def mark_failed(..., error: str) -> None: ...
    async def mark_unknown(...) -> None: ...
```

## 4. Program Call Flow

完整时序图见 [`docs/langgraph-checkpoint-sequence.mermaid`](./langgraph-checkpoint-sequence.mermaid)。类图见 [`docs/langgraph-checkpoint-class.mermaid`](./langgraph-checkpoint-class.mermaid)。

### 4.1 新消息

`POST /api/chat/stream` 进入 `ChatService.stream()`，会话锁保证同一会话内的轮次顺序。服务先为本轮生成 `input_message_id` 和新的 `checkpoint_ns`，再把用户消息以幂等方式写入 `SQLiteMemory`。能力路由和 `infer_strategy()` 只对本轮新消息执行一次。

`AgentCheckpointManager` 创建 `thread_id` 和运行索引。`AgentEngine` 构造初始状态，把当前用户消息放在上下文末尾，并清空 `final_answer`、`pending_tool_calls`、计划结果和错误字段。图运行期间，LangGraph 在每个节点超级步后写入 checkpoint。事件桥只负责当前流，不进入 checkpoint。

图完成后，服务用 `input_message_id` 和 `run_id` 幂等写入助手最终消息，再将运行索引标记为 `completed`。如果中断，服务保留最新 checkpoint，运行索引标记为 `interrupted`，并向可用的客户端事件或查询接口提供恢复 token。

### 4.2 显式恢复

恢复请求先验证 token 和运行索引，再读取指定 checkpoint。服务重新绑定 `RuntimeContext` 和权限，不追加用户消息，不重新做意图路由。引擎根据 checkpoint 策略选择对应图，并把 `checkpoint_id` 传给 LangGraph。

图从指定 checkpoint 继续执行。工具节点首先查 ledger。已经成功的调用直接回填结果，状态未知的副作用调用进入查询或人工处理分支。恢复产生的新事件流只包含本次恢复产生的事件，不重放上一轮的 `assistant_delta`。

### 4.3 审批恢复

工具节点在真实执行前登记审批记录并暂停图。审批决定写入持久化审批表，再由同一运行的恢复入口继续执行。进程重启后，pending 审批仍然需要用户明确决定，任何启动恢复流程都不能隐式批准。

## 5. Required Packages

- `langgraph>=0.6,<0.7`，当前项目已有，用于 StateGraph 与 checkpoint 接口
- `aiosqlite`，新增，用于 `AsyncSqliteSaver` 的异步 SQLite 连接
- `fastapi>=0.110,<1`，当前项目已有，用于恢复请求接口
- `pydantic>=2.6,<3`，当前项目已有，用于 `execution_mode` 和恢复 token 校验
- `pytest>=8,<9`，当前开发依赖已有，用于 checkpoint、恢复、权限和幂等测试
- `pytest-asyncio>=0.23,<1`，当前开发依赖已有，用于异步 saver 与图恢复测试

不建议为本阶段引入新的外部数据库。SQLite 足以支持单实例或低并发部署。多实例部署需要共享存储、写入协调或迁移到 LangGraph 官方支持的服务端 saver，这属于后续部署演进。

## 6. File List

以下是实现阶段预期的文件清单。本次设计阶段只创建文档文件。

### 6.1 配置与装配

- `pyproject.toml`
- `config.example.yaml`
- `src/react_agent/config.py`
- `src/react_agent/factory.py`
- `src/react_agent/runtime/lifecycle.py`

### 6.2 checkpoint 基础设施

工作区当前存在一个未跟踪的初始文件 `src/react_agent/agent/checkpoint.py`。它只作为本次分析的现状输入，不作为最终模块边界。

- `src/react_agent/checkpoint/__init__.py`
- `src/react_agent/checkpoint/store.py`
- `src/react_agent/checkpoint/identity.py`
- `src/react_agent/checkpoint/metadata.py`
- `src/react_agent/checkpoint/run_index.py`
- `src/react_agent/checkpoint/migrations.py`
- `src/react_agent/checkpoint/tool_ledger.py`
- `src/react_agent/checkpoint/approval_store.py`
- 清理 `src/react_agent/agent/checkpoint.py`

### 6.3 图与引擎

- `src/react_agent/agent/graph.py`
- `src/react_agent/agent/engine.py`
- `src/react_agent/agent/state.py`
- `src/react_agent/agent/nodes.py`
- `src/react_agent/agent/routing.py`

### 6.4 聊天、权限与 API

- `src/react_agent/api.py`
- `src/react_agent/chat/service.py`
- `src/react_agent/runtime/lifecycle.py`
- `src/react_agent/permissions.py`
- `src/react_agent/request_context.py`
- `src/react_agent/tools/base.py`

### 6.5 未来测试文件

- `tests/test_checkpoint_store.py`
- `tests/test_checkpoint_identity.py`
- `tests/test_checkpoint_resume.py`
- `tests/test_checkpoint_permissions.py`
- `tests/test_checkpoint_tool_idempotency.py`
- `tests/test_checkpoint_restart.py`
- `tests/test_checkpoint_long_task_boundary.py`

## 7. Task List

任务数量限制为五个，按依赖排序。每个任务包含至少三个相关文件。

### T01 项目基础设施与 checkpoint 生命周期

- **Priority**：P0
- **Source Files**：`pyproject.toml`、`config.example.yaml`、`src/react_agent/config.py`、`src/react_agent/factory.py`、`src/react_agent/runtime/lifecycle.py`
- **Dependencies**：无
- **内容**：增加 checkpoint 数据库路径和保留策略配置，加入 `aiosqlite`，创建 `AsyncSqliteSaver`、运行索引和连接生命周期，处理 WAL、初始化、关闭和装配失败回滚。

### T02 checkpoint 身份、运行索引与状态访问

- **Priority**：P0
- **Source Files**：`src/react_agent/checkpoint/__init__.py`、`src/react_agent/checkpoint/store.py`、`src/react_agent/checkpoint/identity.py`、`src/react_agent/checkpoint/metadata.py`、`src/react_agent/checkpoint/run_index.py`、`src/react_agent/checkpoint/migrations.py`
- **Dependencies**：T01
- **内容**：实现 `thread_id`、`checkpoint_ns`、`checkpoint_id`、`run_id` 和恢复 token，建立用户与会话隔离校验，记录运行状态、图版本和 checkpoint 进度。

### T03 ReAct 与 Plan-and-Execute 图恢复

- **Priority**：P0
- **Source Files**：`src/react_agent/agent/graph.py`、`src/react_agent/agent/engine.py`、`src/react_agent/agent/state.py`、`src/react_agent/agent/nodes.py`、`src/react_agent/agent/routing.py`
- **Dependencies**：T01、T02
- **内容**：两张图共用 checkpointer，支持新消息和显式恢复，保持策略由意图决定，恢复时使用 checkpoint 策略，保存并校验 `graph_version`，处理取消和断流后的 resumable 状态。

### T04 聊天 API、权限审批与工具副作用防重

- **Priority**：P0
- **Source Files**：`src/react_agent/api.py`、`src/react_agent/chat/service.py`、`src/react_agent/runtime/lifecycle.py`、`src/react_agent/permissions.py`、`src/react_agent/tools/base.py`、`src/react_agent/checkpoint/tool_ledger.py`、`src/react_agent/checkpoint/approval_store.py`
- **Dependencies**：T02、T03
- **内容**：增加显式执行模式和恢复 token，确保消息只追加一次，重新绑定权限上下文，持久化审批等待状态，并用 ledger 和幂等键保护有副作用工具。

### T05 测试、清理策略与运行运维

- **Priority**：P0
- **Source Files**：`tests/test_checkpoint_store.py`、`tests/test_checkpoint_identity.py`、`tests/test_checkpoint_resume.py`、`tests/test_checkpoint_permissions.py`、`tests/test_checkpoint_tool_idempotency.py`、`tests/test_checkpoint_restart.py`、`tests/test_checkpoint_long_task_boundary.py`
- **Dependencies**：T01、T02、T03、T04
- **内容**：覆盖存储、图恢复、API 新消息边界、权限、审批、工具幂等、重启恢复和长任务隔离。补充 checkpoint 保留、过期清理、损坏数据诊断和备份恢复验证。

## 8. Shared Knowledge

- Agent 模式由当前用户消息意图决定，配置不指定 `react` 或 `plan-and-execute`。
- 不保留独立的 `PlanAndExecuteAgent` 类。两种模式由同一个 `AgentEngine` 管理不同 StateGraph。
- 新消息默认使用新的 `checkpoint_ns`，显式恢复才读取已有 checkpoint。
- `request_id`、`run_id`、`input_message_id` 和 `checkpoint_id` 不能混用。
- `checkpoint_id` 由 LangGraph 生成，应用只保存、校验和引用它。
- `thread_id` 必须包含用户隔离范围，不能只使用可猜测的 `session_id`。
- `checkpoint_ns` 是逻辑运行边界，同一会话可以拥有多个运行和多个历史断点。
- checkpoint 只保存可序列化的业务状态，不保存模型、工具、连接、事件桥和 Future。
- `permission_mode` 的 checkpoint 快照用于审计和校验，实际权限来自恢复请求并采用更严格策略。
- 只读工具可以按策略重试。有副作用工具必须经过 execution ledger 和幂等检查。
- 工具执行成功和 checkpoint 提交之间仍可能发生故障，因此外部系统应提供幂等键或查询接口。
- 普通 Agent checkpoint 不接管长任务 WATCH / WAKEUP。长任务状态仍由 `SQLiteTaskStore` 和既有调度器管理。
- 恢复事件流只发送恢复后产生的新事件，不重放历史增量。
- checkpoint 数据包含用户消息、工具结果和计划内容，应设置文件权限、保留期限、备份和脱敏策略。
- 单会话锁防止当前进程中同一会话并发写入。多进程部署需要额外的运行租约或迁移到共享 saver。

## 9. Task Dependency Graph

```mermaid
graph TD
    T01["T01 基础设施与 checkpoint 生命周期"]
    T02["T02 身份、运行索引与状态访问"]
    T03["T03 图恢复"]
    T04["T04 API、权限与副作用防重"]
    T05["T05 测试与运维"]

    T01 --> T02
    T01 --> T03
    T02 --> T03
    T02 --> T04
    T03 --> T04
    T01 --> T05
    T02 --> T05
    T03 --> T05
    T04 --> T05
```

## 10. 测试策略

### 10.1 存储与身份

- saver 首次启动创建 LangGraph 表，重复启动不破坏数据
- WAL、busy timeout、连接关闭和装配失败回滚行为正确
- 不同用户和不同会话的 `thread_id` 无法互相读取
- 同一会话不同 `checkpoint_ns` 互不覆盖
- 显式 `checkpoint_id` 读取精确版本，缺少 checkpoint 返回明确错误
- 恢复 token 过期、签名错误、会话不匹配和用户不匹配均被拒绝
- checkpoint metadata 的策略和 graph version 校验失败时拒绝恢复
- 数据库损坏和旧版本状态字段缺失能给出可诊断错误

### 10.2 图恢复

- ReAct 在模型节点后崩溃，恢复后从正确后继节点继续
- ReAct 在工具调用前后崩溃，成功工具结果不会重复应用
- Plan-and-Execute 在规划后恢复
- Plan-and-Execute 在第 N 个计划步骤恢复
- 计划汇总节点前恢复后不重新规划
- 已完成运行不能被普通新消息自动恢复
- 同一新消息不会重复追加到 checkpoint 和 SQLiteMemory
- 新消息不会读取上一轮的 `final_answer`、`pending_tool_calls` 或计划结果
- 策略与图版本不匹配时拒绝恢复
- 断流和进程重启后可以读取最近可用断点

### 10.3 权限与审批

- `full_access` 运行和恢复保持当前工具白名单
- `ask_for_approval` 每次有副作用工具仍然进入审批
- pending 审批在服务重启后不会自动批准
- 审批拒绝、过期和权限变化能安全终止工具调用
- 恢复请求不能通过 token 提升用户权限
- 当前工具目录减少时，恢复只使用当前允许的工具集合

### 10.4 副作用与长任务

- 已成功的 `tool_call_id` 恢复时复用结果
- `running` 和 `unknown` 状态不会盲目重新删除、部署或提交
- 外部幂等键在重试中保持稳定
- 同一长任务 dedup key 不会重复登记
- 普通图恢复不会轮询 WATCH
- WAKEUP 仍按现有 `wakeupKey` 幂等写回

## 11. Anything UNCLEAR

以下事项需要在实现前由产品和部署方确认，当前设计给出默认选择。

1. **恢复入口形式**。默认使用 `resume_token`，并保留内部 `checkpoint_id` 查询接口供管理台使用。若产品需要让用户直接选择历史断点，需要补充 checkpoint 列表 API 和可见性规则。
2. **断流后的运行策略**。默认客户端断开后保留最近 checkpoint，并要求显式恢复。若需要后台继续执行，需要增加独立运行队列和租约，不能把 SSE 连接当作运行生命周期。
3. **checkpoint 保留期限**。默认按运行完成状态和时间清理，未完成运行保留更久。具体天数、归档和合规删除周期尚未确定。
4. **敏感状态加密**。当前项目没有现成的 checkpoint 字段级加密机制。默认依赖数据库文件权限和部署磁盘加密。涉及高敏感工具时需要增加应用层加密或禁止保存敏感返回值。
5. **多实例部署**。当前设计面向单实例 SQLite。若服务横向扩容，需要确认共享文件系统、单写者策略，或改用支持并发服务端 saver。
6. **审批交互**。默认把审批等待改造为持久化记录和可恢复 interrupt。若暂时保留进程内 Future，服务重启后的 pending 运行必须标记为需要重新发起审批，不能直接继续执行。

## 12. 风险与缓解措施

| 风险 | 影响 | 缓解措施 |
|---|---|---|
| SQLite 写入竞争 | 高并发时 checkpoint 延迟或失败 | WAL、busy timeout、单实例运行锁、失败重试和明确错误事件 |
| 节点执行与 checkpoint 提交之间崩溃 | 工具可能已经产生副作用但状态尚未提交 | tool execution ledger、外部幂等键、unknown 状态人工处理 |
| 工具参数包含敏感信息 | checkpoint 泄露凭据或隐私 | 参数摘要、脱敏、字段加密、文件权限、保留期清理 |
| 策略或 graph version 变化 | 旧 checkpoint 无法安全继续 | metadata 校验、版本迁移或拒绝恢复并提供新运行 |
| 工具目录变化 | 恢复时执行了已撤销工具 | 当前请求工具白名单与 checkpoint 快照交集校验 |
| 审批 Future 丢失 | 重启后误执行或运行永久等待 | 持久化 approval record，恢复时保持拒绝默认值 |
| 同一会话并发恢复 | 两个运行互相覆盖记忆或工具副作用 | 会话锁、run index 状态 CAS、运行级租约 |
| 长任务边界混淆 | 重复轮询或重复唤醒 | 保持 `SQLiteTaskStore` 作为长任务唯一状态机 |
| checkpoint 无限增长 | 磁盘占用持续增加 | 运行完成保留策略、未完成运行保护、备份后清理、监控指标 |

## 13. 架构结论

推荐采用独立 `AsyncSqliteSaver`、稳定会话 `thread_id`、每轮独立 `checkpoint_ns`、显式恢复 token 和运行索引。新消息永远从新 namespace 开始，恢复必须由用户请求明确触发。图状态、聊天记忆、工具 ledger、审批记录和长任务状态分别保存，各自负责自己的恢复语义。

这一设计能覆盖 ReAct 和 Plan-and-Execute 的节点级断点续跑，也能直接解决上一轮输出冒泡到当前轮的问题。它不会把外部工具副作用自动变成 exactly-once，因此实现阶段必须把 ledger、审批持久化和幂等键作为 P0 工作完成。

## 14. 当前落地范围

本轮代码已经落地以下能力。

- 两张图都通过 `StateGraph.compile(checkpointer=...)` 接入 `AsyncSqliteSaver`
- checkpoint 使用独立的 `agent_checkpoints.db`，不复用聊天记忆和长任务数据库
- 新聊天请求默认生成独立的 `thread_id`，不会自动读取上一轮图状态
- API 和 Runtime 支持显式传入 `checkpoint_thread_id` 与 `checkpoint_resume`
- 恢复前校验用户、会话和 conversation 归属，并用当前请求重新覆盖工具白名单
- checkpoint 连接纳入工厂回滚、Runtime 停机和装配资源关闭
- 已验证 ReAct 中断后重建 `AgentEngine` 可从最近已提交节点继续执行
- 已验证 ReAct 与 Plan-and-Execute 的完成状态都写入 checkpoint

本轮没有把外部副作用工具 ledger、持久化审批记录、恢复 token 签名和
`checkpoint_ns` 运行索引一起实现。当前接口使用独立的运行级 `thread_id`
隔离新旧运行，因此已经避免同一会话内的状态污染。副作用工具在恢复时仍可能
重新执行，必须依赖工具自身幂等能力。多实例共享 SQLite、字段级加密和过期清理
也仍属于后续运维能力。
