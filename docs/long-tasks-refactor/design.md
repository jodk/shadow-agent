# 长任务内部重构｜增量架构与任务设计

依据 [PRD](prd.md)。以下是实施计划，不是已完成的代码变更。`L/` 代表 `src/react_agent/long_tasks/`，花括号逐项展开。

## A · 系统设计

### 1. 方案与依赖方向

把 `manager.py`（1959 行）、`store.py`（1528 行）、`nominator.py`（859 行）分别替换为同名常规子包。**按副作用归属拆分**：提名只产生候选字典，管理器决定何时推进，仓库决定一次写入能否成立，宿主适配器负责会话幂等。沿用 asyncio、LangGraph 和 SQLite，不引入新框架、队列、模型或数据迁移。

`observer → nominator / manager.register`；`manager → graph、intervention、store、MCP 与投递适配器`，仅从 `nominator` 取协议版本与兼容解析入口；`manager、store、nominator → task_rules → payload`。`store` 与 `nominator` 互不导入，不反查管理器；图只消费实例，不导入具体类。子包内部直接导入定义模块，不经自身 `__init__` 绕回。三个 `__init__.py` 只做显式导出，不留同名旧文件、通配转发、运行时挂方法或共享 `self` 的多继承 mixin。

### 2. 文件清单与职责迁移

| 集合 | 相对路径 | 实现边界 |
|---|---|---|
| F1 共用 | 新增 `L/task_rules.py`、`tests/test_long_task_contracts.py`；调整 `L/{store,manager,nominator,observer,intervention}.py` 的同源规则及引用 | 从 Store 提取时间、数值、终态、暂停、截止、租约及唤醒键规则；合并合同摘要算法。先在旧布局验证，再交接。 |
| F2 调度 | `L/manager.py` → `L/manager/{__init__,core,dependencies,watch,poll,terminal,delivery}.py`；调整 `L/graph.py` | `core` 持有生命周期、登记/恢复、扫描、活跃集合、查询与取消；`dependencies` 检查热更新与工具路由。`watch` 实现六节点与 MCP 前置检查；`poll` 负责令牌交接、退避、非终态提交及异常释放；`terminal` 统一外部锁定与内部失败、超时、取消证明；`delivery` 负责 WAKEUP、载荷与旧回调。 |
| F3 持久化 | `L/store.py` → `L/store/{__init__,base,sqlite,rows,watch,terminal,wakeup}.py` | `base` 原 ABC；`sqlite` 持有连接、初始化、事务、登记、查询、通用写入、族记录及 `edit_watch`。`rows` 管行编解码、任务读写与事件 SQL；`watch` 管领取、完成、令牌 CAS 和迟到事件；`terminal` 管锁定与派生；`wakeup` 管四种投递变更及父记录同步。 |
| F4 提名 | `L/nominator.py` → `L/nominator/{__init__,submission,declaration,policy,contract,fixability}.py` | `submission` 编排解析、新旧去重键与候选组装；`declaration` 识别声明、身份、别名和严格旧协议；`contract` 构造监听参数、终态定义与合同，依赖 `declaration`、`policy`；`policy` 解析默认值、环境覆盖与退避参数；`fixability` 仅评分。 |
| F5 集成 | `README.md`、`docs/runtime-upgrade.md`、`docs/system_design.md` | 更新代码导读、步骤与用例、现行文件清单；交付时逐项记录实际删除依据、保留原因、未验证范围。历史阶段记录不重写。 |

原位保留 `L/{__init__,context,tools_base,conn_ctx,payload,state_equiv,proof,mcp_client,wakeup}.py`。`observer.py` 仍负责自动观察和可见结果；`intervention.py` 仍负责脱敏投影、授权、审计及人工处置，二者只换共享规则引用。`graph.py` 只改节点绑定，不改状态、节点名与条件边。

### 3. 数据与接口

图中 `Task` 表示现有字典，方法仅画关键参数；**不新增持久化类**。所有对外参数顺序、关键字限制、默认值、同步/异步、返回及异常以拆分前源码为准。

```mermaid
classDiagram
    class Task {
        <<TypedDict>>
        +str id
        +str kind
        +str dedupKey
        +dict contract
        +int leaseEpoch
        +dict executionToken
        +int adminVersion
        +str wakeupKey
    }
    class AsyncMCPTaskManager {
        +AsyncTaskStore store
        +WakeupAdapter wakeup_adapter
        +WatchSteps watch
        +DeliverySteps delivery
        +__init__(store, wakeup_adapter, terminal_callback, owner, lease_seconds, scan_interval_seconds, call_timeout_seconds, mcp_call, tools)
        +register(user_id, conversation_id, task) Task
        +restore() int
        +run_once(wait, now)
        +get_task(task_id, user_id, conversation_id) Task
        +cancel_task(task_id, user_id, conversation_id, reason) dict
        +intervene(task_id, body) dict
        +shutdown()
    }
    class WatchSteps {
        +__init__(runtime, poll, terminal)
        +_watch_call_tool(state) dict
        +_watch_process_result(state) dict
        +_watch_lock_terminal(state) dict
    }
    class DeliverySteps {
        +__init__(runtime)
        +_wakeup_prepare(state) dict
        +_wakeup_deliver(state) dict
        +_wakeup_complete(state) dict
        +_wakeup_fail(state) dict
    }
    class AsyncTaskStore {
        <<abstract>>
        +register_once(user_id, conversation_id, task) Task
        +get(user_id, conversation_id, task_id) Task
        +claim(user_id, conversation_id, task_id, owner, lease_seconds) Task
        +complete(user_id, conversation_id, task_id, task, owner) bool
        +lock_terminal_and_derive_wakeup(user_id, conversation_id, task_id, owner, terminal_state, state_version, evidence, proof_chain, result) dict
    }
    class SQLiteTaskStore {
        -Connection _conn
        -RLock _lock
        +__init__(path)
        +edit_watch(user_id, conversation_id, task_id, version, retry_wakeup)
        +close()
    }
    class WakeupAdapter {
        +deliver(user_id, conversation_id, wakeup_task, payload) bool
    }
    AsyncMCPTaskManager *-- WatchSteps
    AsyncMCPTaskManager *-- DeliverySteps
    AsyncMCPTaskManager --> AsyncTaskStore
    AsyncTaskStore <|-- SQLiteTaskStore
    AsyncTaskStore --> Task
    DeliverySteps --> WakeupAdapter
```

**组合方式**

- `core` 构造 `Poll`、`Terminal`、`WatchSteps`、`DeliverySteps`，每实例只编译两图一次。用窄 `Protocol`（放在消费模块）声明所需运行时字段，传入管理器实例，按调用时读取 `store/_owner/_lease_seconds/_call_timeout_seconds/_mcp_call/_tools/wakeup_adapter/terminal_callback`，不复制可变依赖。`WatchSteps → Terminal → Poll`，WATCH 也直接用 `Poll`；`Poll` 不反调终态服务，重试耗尽由调用方转终态。旧回调共用 `delivery` 的独立调用函数。
- `build_watch_graph(manager)`、`build_wakeup_graph(manager)` 分别直接绑定 `manager.watch._watch_*`、`manager.delivery._wakeup_*`。管理器保留实际领取和 `finally` 清理的 `_advance_watch`；仅为现有直接调用保留三个显式异步入口 `_wakeup_deliver/_wakeup_complete/_wakeup_fail(state)`，以及供 `intervention` 使用的 `_finalize_with_internal_evidence`，不镜像全部协作者方法。
- `SQLiteTaskStore(AsyncTaskStore)` 实现原公开方法，持锁、开事务并显式传入**同一个** `sqlite3.Connection`，如 `with self._tx() as conn: return terminal.lock_and_derive(conn, …)`。操作函数直接调用 `rows`，不接收 Store、不另开事务、不提交、不跨 `await`；读操作仍受同一 `RLock` 保护。保留 `store._conn` 为实际执行 SQL 的连接。

### 4. 调用与恢复

```mermaid
sequenceDiagram
    participant H as 宿主 / Observer
    participant N as nominator
    participant M as AsyncMCPTaskManager
    participant W as WatchSteps
    participant S as SQLiteTaskStore
    participant D as DeliverySteps
    participant A as SessionWakeupAdapter
    H->>S: __init__(path)
    H->>M: __init__(store, wakeup_adapter, ...)
    H->>M: restore() → list 并按原条件启动
    H->>N: parse_async_task_submission(result, submit_tool, strict_legacy=True)
    N-->>H: 候选；无效或 decision=none 则不登记
    H->>M: register(user_id, conversation_id, task)
    M->>S: 有 family 先 upsert_family，再 register_once
    S-->>M: 返回已有或新建记录
    M->>S: run_once → list → claim
    M->>W: WATCH 图：校验合同、交接令牌、检查前置条件
    W->>W: _watch_call_tool → _watch_process_result
    alt 非终态、旧结果或外部证据不足
        W->>S: complete（条件提交或丢弃）
    else 可锁定终态
        W->>S: 经 Terminal 调 lock_terminal_and_derive_wakeup
        S-->>W: locked / duplicate / reason
    end
    opt 查询或人工处置
        H->>M: get_task 或 intervene
        M->>S: get；允许的人工变更经 edit_watch 复核版本
    end
    M->>D: 后续扫描 → WAKEUP 图
    D->>S: get
    alt 已 ACKED
        D->>S: complete_wakeup(owner=None)
    else 到期 PENDING
        D->>S: claim_wakeup，成功且租约仍有效才投递
        D->>A: deliver → append_wakeup_message_once
        alt 宿主确认
            D->>S: ack_wakeup 成功后另一次提交 complete_wakeup
        else 未确认
            D->>S: fail_wakeup
        end
    end
    H->>M: shutdown()
    H->>S: close()
```

无物理删除接口；取消是条件终态更新，不能删行。图示为主路径，旧仓库与旧回调分支见下文。

### 5. 待明确事项

无阻塞项。兼容范围包括已使用的私有钩子，不承诺所有私有实现路径。删除前检查源码、字符串导入、包导出、示例、配置样例和测试；证据不足则保留。尤其不要合并 WATCH 的可比版本判断与 SQLite 的旧字符串回退，也不要把热更新的宽松工具查找用于处置授权。

## B · 实施计划

### 6. 依赖

沿用 `pyproject.toml`：Python ≥3.10，`langgraph>=0.6,<0.7`，可选 `mcp>=1.30,<2`，开发用 `pytest>=8,<9`、`pytest-asyncio>=0.23,<1`；`sqlite3`、`asyncio`、`typing` 为标准库。现有 setuptools 从 `src` 发现常规子包，无新增依赖或配置。

### 7. 有序任务与独占写集

| ID | 任务 / 源文件（见 §2） | 依赖 | 优先级 | 完成条件 |
|---|---|---|---|---|
| T01 | 项目基础设施 · F1；集中核对 `config.example.yaml`、`L/__init__.py`、`pyproject.toml`（三者只读） | 无 | P0 | 先记录原始全量基线；新增导入、签名、旧 Store 与回调特征测试，旧布局跑通后提取共享规则并冻结契约。 |
| T02 | 调度与两图 · F2 | T01 | P0 | 图节点、时钟和注入钩子、取消、处置、重启投递通过。 |
| T03 | SQLite 事务与状态迁移 · F3 | T01 | P0 | 两连接以上并发查重、旧行读取、过期接管、派生中断回滚及父子同步通过。 |
| T04 | MCP 提名与合同 · F4 | T01 | P0 | 固定输入与时间比对新旧合同、摘要、策略、评分、去重键和严格旧协议。 |
| T05 | 集成回归与导读 · F5 | T02、T03、T04 | P0（导读 P1） | 三包齐备后全量对比，验证安装包导入、CLI、文档链接和删除清单。 |

**并发边界**：T01 完成后才交接三个旧文件。T02 独占 `manager.py → manager/` 与 `graph.py`，T03 独占 `store.py → store/`，T04 独占 `nominator.py → nominator/`。每组一次切换对应旧文件与新包，可对另外两组的旧实现独立验证。公共规则、根入口、观察器、人工处置与测试此时只读；不得跨组补丁。等三组结果齐全再集成；契约偏差交原写集修复。

### 8. 固定跨模块契约与验收

1. **导入**：根包 `__all__` 仍惰性解析 `AsyncMCPTaskManager / AsyncTaskStore / SQLiteTaskStore / parse_async_task_submission / parse_submission`；三个子包逐项保留原 `__all__`、显式使用的常量与函数，包括 `manager.TerminalTaskCallback`、`manager.parse_async_task_submission`、`store.TERMINAL_STATES`、ID 校验、`task_deadline_passed/watch_paused`、`nominator.settings_env`。两解析名指向同一函数；Observer 继续运行时取 `nominator.parse_async_task_submission`。以父包导入后为基线，提名不额外加载长任务图、MCP SDK 或宿主。
2. **共享函数**：`task_rules` 提供 `iso(now=None)`、`number(value, default=0.0)`、`as_int(value, default=0)`、`is_terminal_task(task)`、`watch_paused(task)`、`task_deadline_passed(task, now)`、`owns_lease(task, owner, now, epoch=None)`、`wakeup_key(user_id, conversation_id, task, version)`、`contract_hash(contract)`；保持旧语义，摘要排除 `contractHash`。替换跨层 `store._*` 导入；原 `_iso` 与 `_now_iso` 同为 UTC 毫秒格式，合并一处，动态调用 `time.time()`。
3. **候选 → 登记**：`parse_submission(result, *, submit_tool, …) → dict | None`。MCP 错误先拒绝，显式无效声明不回落；自动观察 `strict_legacy=True` 只认同一业务对象，显式解析保留宽别名。共用评分、宿主连接捕获与候选组装，保留新旧首查、证据源数、旧 JSON 空格及字段差异；`stateField`、参数、连接摘要和观察器默认策略变更后同步摘要。`register_once` 在 `BEGIN IMMEDIATE` **后**按用户、会话、`dedupKey` 查重，主键兜底，不新增唯一约束。
4. **图与竞争**：WATCH `validate_contract → acquire_token → check_preconditions → call_watch → process_result → lock_terminal`；WAKEUP `prepare_wakeup → deliver_wakeup → complete_wakeup / fail_wakeup`，保留提前结束及 ACKED 短路。保留 `_watch_graph/_wakeup_graph`、`ensure_started`、`_scheduler_task/_child_tasks/_pause_requested/_intervening` 与可替换 `_mcp_call/wakeup_adapter`。WATCH 不用模型；按原步骤复核 owner、有效期、`leaseEpoch`、令牌及版本。旧图不得提交或释放新租约。锁定、令牌释放、派生唯一 WAKEUP 与事件同事务，异常整体回滚，拒绝不拿快照覆盖。
5. **旧实现与投递**：不增加 ABC 必选方法，保留按方法覆盖判断能力；`due_only/expected_epoch/late_event/expected_task/cancel_requested` 仅传给原支持它们的 SQLite 方法。锁定结果 `None` 沿用 `update` 与直接回调，拒绝或重复不走回退。成功但未派生时直接回调；已派生则只在 WAKEUP 投递，优先适配器，缺失才调用同步或异步 `terminal_callback(user_id, conversation_id, task, state, result)`，异常不算 ACK。`DISPATCHING` 等 ACK 窗口和租约均过期才处理超时；ACK 前靠原会话和 `wakeupKey` 去重，ACK 后只补 DONE。解读默认关闭，不承诺模型或任意回调恰好一次。
6. **处置**：`admin_tasks/intervene` 沿用 `project_task/intervene`，按归属、`adminVersion`、可用动作和精确注册路由校验。普通 `cancel_task` 尽力远端取消后条件锁定；管理取消先本地锁定再按授权调用。恢复不解锁终态，重投仅复用原失败未确认通知；补偿限失败/取消、有声明及有效身份与连接，先事务占位再远调，结果不明不自动重做。

**测试与文档映射**（测试路径相对 `tests/`，T05 同步到 `docs/runtime-upgrade.md`）：T01 新增 `test_long_task_contracts.py`，用临时触发器拒绝向 `task_events` 插入 `event_type='terminal_locked'` 的记录，断言父任务未锁定、无残留 WAKEUP；固定样例比较新旧声明输出，排除随机 ID。

| 入口 | 原有回归 |
|---|---|
| `nominator/submission.py`、`observer.py` | `test_harness_mcp_contracts.py`、`test_long_tasks_integration.py`（别名、观察器替换、工厂、API 与节点集合） |
| `manager/core.py`、`store/{sqlite,watch,terminal}.py` | `test_long_task_dedup.py`（并发 SQL 顺序、旧行）、`test_long_tasks_kernel.py`（证据拒绝、令牌与派生原子性） |
| `manager/{watch,poll,terminal,delivery}.py`、`store/wakeup.py`、`wakeup.py` | `test_lease_wakeup.py`（同名接管、取消竞争、ACK 前后崩溃、回调失败）、`test_session_delivery.py`（会话重放、解读边界） |
| `manager/dependencies.py`、`intervention.py` | `test_long_task_{admin_control,intervention,compensation}.py`（暂停、脱敏、版本、授权与补偿） |

改造前后在同一环境的隔离副本执行 `.venv/bin/python -m pytest -q`；从当前工作树按白名单复制所需源码、测试、示例和项目元文件，含未跟踪输入，排除真实 `config.yaml`、`data/` 及其链接。只用临时配置、临时库或 `:memory:`。按用例对比失败与跳过，无新增失败、不删减或跳过规避回归。另在临时目录构建安装包，从源码树外检查导入和 CLI；不改宿主、真实配置、库格式或既有工作区改动。

### 9. 任务依赖图

```mermaid
graph LR
    A[T01 基线与共享契约] --> B[T02 调度与图]
    A --> C[T03 仓库事务]
    A --> D[T04 提名与合同]
    B --> E[T05 集成与导读]
    C --> E
    D --> E
```
