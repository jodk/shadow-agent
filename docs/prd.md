# PRD: react_agent_harness_refactor

## 1. 项目信息

- **Language**：中文
- **Programming Language**：Python 3.12（沿用现有 `react_agent` 技术栈：LangGraph、Pydantic、SQLite、FastAPI）
- **Project Name**：`react_agent_harness_refactor`
- **原始需求复述**：使用 software-company 技能组建新的软件开发团队，重构项目下的 Agent：
  1. 实现专利文档中的异步长任务持久化调度能力；
  2. 参照 DeepSeek Harness 的灵活性，方便提示词、工具、MCP、Skill 的集成；
  3. 开发代码具备清晰的中文注释；
  4. 保持现有项目能力与公开接口可用，不破坏已有测试与使用方式。

> 说明：本 PRD 为默认的**简单 PRD**，聚焦“要做什么、做到什么程度”，不展开模块设计和代码实现。

## 2. 产品定义

### Product Goals

1. **专利能力闭环**：让 Agent 能根据 MCP 提交响应动态声明监听方式，并把异步长任务可靠地持久化、调度、恢复和一次性通知，覆盖专利交底书与申请初稿中的核心方法链。
2. **Harness 式扩展灵活性**：让提示词、工具、MCP、Skill、插件与 Hook 通过可组合的注册/中间件机制接入，新增能力尽量通过配置或插件完成，而不是修改 Agent 核心节点。
3. **兼容、可测、可维护**：在保持既有 API、CLI、FastAPI 路由、配置与 54 个测试通过的前提下完成重构；新增/修改代码具备清晰中文注释，关键路径有自动化测试覆盖。

### User Stories

1. **作为接入异构 MCP 服务的平台工程师**，我希望提交工具返回不同字段名或不同嵌套格式时，系统都能自动解析出任务 ID、监听工具、参数、周期、超时和终态，这样接入新服务时不需要修改 Agent 核心代码。
2. **作为平台运维负责人**，我希望服务重启或多实例部署时，长任务能通过租约自动接管，且同一终态只通知一次，这样不会丢任务、重复轮询或重复打扰用户。
3. **作为 Agent 扩展开发者**，我希望通过插件、PromptSection、工具中间件和 Hook 注册提示词、执行策略与上下文增强，这样可以在不改核心节点的前提下扩展 Agent 行为。
4. **作为 MCP 使用者**，我希望 MCP 工具按服务命名空间隔离、按需加载、断线后自动重连，并把服务器指令注入系统提示词，这样可以减少上下文占用并提升连接稳定性。
5. **作为 Skill 作者**，我希望用 `SKILL.md`/flat Markdown 和 frontmatter 描述 Skill，默认只暴露轻量目录，模型或用户按需加载完整说明，这样 Skill 数量增加时不会挤占上下文。

## 3. 技术规范

### Requirements Pool

#### P0：Must have（本次重构必须完成）

**A. 专利长任务能力**

| ID | 需求 | 可度量验收标准 |
| --- | --- | --- |
| P0-LT-01 | **通用提交响应解析**：支持结构化对象、嵌套对象、JSON 字符串；优先解析 `_meta["io.mcp.longtask"]`，并支持顶层字段回退。 | 能识别外部任务 ID 候选 `taskId`/`jobId`/`bizId`/`requestId`（含 snake_case、`taskKey`、`handle`）、监听工具 `monitorTool`/`listenerTool`/`pollTool`/`watchTool`、监听参数 `monitorArgs`/`listenerArgs`/`watchArgs`/`pollArgs`、周期 `pollIntervalSeconds`/`schedulePeriod`/`intervalSeconds`、超时 `timeoutSeconds`/`maxDurationSeconds`、终态 `terminalStates`/`finalStates`；对每个候选别名至少有 1 条解析测试，缺失关键字段时不误纳管。 |
| P0-LT-02 | **监听参数与默认策略**：响应未提供监听参数时，优先复制提交工具参数，否则用外部任务 ID 构造默认参数；未提供周期、超时、终态时使用系统默认值。 | 监听参数缺失场景有自动化测试；默认周期/超时/终态可配置；终态支持 success/failure/canceled 分组与通用列表，状态归一化覆盖 PENDING/RUNNING/SUCCESS/FAILED/CANCELLED/TIMEOUT/ERROR 语义。 |
| P0-LT-03 | **幂等任务登记**：按规范化外部任务 ID、提交工具标识、监听工具标识生成 `dedupKey`，并兼容旧任务键。 | 同一任务重复提交、字段别名不同或网络重放时，存储中只产生 1 条任务记录、1 个调度实例；已有旧格式任务仍可查询/恢复。 |
| P0-LT-04 | **独立任务存储**：任务记录与会话消息存储分离；保留 `AsyncTaskStore` 抽象，至少提供 SQLite 实现，并保证可替换为文件/关系数据库/键值存储。 | 任务高频更新不写入会话消息表；抽象接口覆盖 upsert/get/list/update/find_by_dedup_key/claim/complete；接口契约测试可在内存或临时 SQLite 上通过。 |
| P0-LT-05 | **租约调度与确定性轮询**：调度器通过条件更新申请/续租任务租约；有效租约期间其他实例不得执行；过期租约可被接管；监听调用不依赖 LLM。 | 双实例竞争测试中仅一个实例获得租约；租约有效时第二实例被拒绝；租约过期后第二实例可接管；调度过程无模型调用。 |
| P0-LT-06 | **动态轮询与超时**：监听结果可返回新的轮询间隔（如 `nextPollIntervalSeconds`），并更新任务 `pollIntervalSeconds` 与 `nextCheckAt`；运行超过 `timeoutSeconds` 转为 TIMEOUT。 | 监听返回新周期后，任务持久化字段和下一次检查时间同步更新；超时测试在时间推进后得到 TIMEOUT，且不再继续轮询。 |
| P0-LT-07 | **条件终态提交与仅一次通知**：终态提交必须原子检查 `terminalNotifiedAt` 与租约有效性；只有成功提交者获得通知权；终态结果经回调/事件适配器写回原会话，调度器不直接依赖会话存储。 | 重复终态、并发终态或迟到事件不产生第二次通知；通知适配器至少覆盖会话回写；会话回写具备 `wakeupKey` 幂等去重；调度器模块不导入会话存储实现。 |
| P0-LT-08 | **错误、重试、取消与查询**：监听工具缺失、调用失败或结果不可解析时按策略重试（次数/退避），达到上限或不可重试时进入错误终态；支持取消任务；保留任务查询与结果接口。 | 可重试错误产生退避与重试计数，超过上限终止；不可重试错误立即终止并保存错误码/信息；取消后终态为 CANCELLED 且不再轮询；`/api/tasks`、详情、cancel、result 与 CLI `tasks` 可用；未终态 result 返回 409。 |
| P0-LT-09 | **重启恢复与多实例接管**：服务启动时扫描未终态 WATCH/WAKEUP 任务，按 dedup 幂等恢复；有效租约等待/跳过，过期租约申请接管；依据 `lastCheckedAt`、`nextCheckAt`、`timeoutSeconds` 决定立即或延迟检查。 | 模拟“有效租约”和“过期租约”两类重启场景：有效租约不被抢占，过期租约被新实例接管并继续监听；恢复过程有日志/计数；不产生重复任务。 |
| P0-LT-10 | **证据校验与证明链兼容**：保留现有终态证据校验（必需证据、最少证据源、版本/校验和冲突检测）与证明链能力，不因本次重构退化。 | 证据不足/冲突时拒绝终态锁定；合法终态生成可离线校验的证明链；相关现有测试全部通过。 |

**B. Harness 式扩展能力**

| ID | 需求 | 可度量验收标准 |
| --- | --- | --- |
| P0-HF-01 | **插件化装配**：提供统一的插件/扩展注册机制，可注册 PromptSection、工具中间件、Hook、MCP 配置、Skill 来源、长任务观察者；Agent 核心不直接依赖具体插件。 | 至少提供 1 个示例插件或测试插件，能通过注册表启用/禁用并影响 Agent 行为；`build_agent` 仍返回兼容的 `BuiltAgent`，旧字段不删除。 |
| P0-HF-02 | **PromptSection 提示词分段装配**：支持有序分段、稳定名称、静态文本或动态 callable、`{{variable}}` 变量插值、工具 guidance 仅在工具暴露时渲染、作用域覆盖/追加、persona 前后缀。 | 分段顺序、变量插值、动态上下文、工具条件渲染、作用域覆盖均有单元测试；现有 `system_prompt` 与 `additional_instructions` 行为保持兼容。 |
| P0-HF-03 | **工具执行流水线**：支持 pre-execute / execute / post-execute 中间件（同步/异步），提供超时、重试、指标、阻断、结果替换、追加上下文能力；保留现有 `ToolRegistry.execute` 签名、`ToolResult` 与 post-call observer。 | 中间件按注册顺序执行；阻断时不调用 handler；替换结果能传给模型；超时/重试/指标有测试；长任务观察者仍能改写结果且现有测试通过。 |
| P0-HF-04 | **MCP 集成增强**：支持 `mcp__<server>__<tool>` 命名空间（可配置兼容旧名）、按需加载工具目录与 `mcp__<server>__load_tools`、捕获服务器 instructions 注入提示词、连接失败策略与指数退避重连、调用超时。 | 模拟 MCP Server 测试覆盖：命名空间、按需加载、instructions 注入、重连/退避、超时；保留 `_meta`、`structuredContent`、`connection_registration`、环境变量展开及现有长任务链路。 |
| P0-HF-05 | **Skill 渐进式披露**：支持 `SKILL.md` 目录包与 flat `.md`；解析 frontmatter（`name`/`description`/`whenToUse`/`metadata`/`disable-model-invocation`/`user-invocable`）；默认只暴露轻量目录，按需加载完整说明；支持用户 `/skill-name` 显式调用。 | 未命中 Skill 时完整正文不进入提示词；模型通过加载工具或用户通过 `/name` 可加载完整说明；`disable-model-invocation` 的 Skill 不暴露给模型；保留 `skill.yaml`、`tools.py` 与现有 BM25/向量能力路由兼容。 |
| P0-HF-06 | **Hook/事件扩展点**：提供轻量 Hook 管理器，支持 `on`/`waterfall`/`emit`，至少覆盖 `agent/pre-step`、`agent/request`、`llm/stream`、`tools/pre-execute`、`tools/post-execute`。 | 插件可监听/修改请求与工具结果；默认无 Hook 时行为与现状一致；现有 `AgentEvent` 与 SSE 事件类型/顺序不变。 |

**C. 工程质量与兼容**

| ID | 需求 | 可度量验收标准 |
| --- | --- | --- |
| P0-QA-01 | **清晰中文注释**：新增/修改的 Python 模块、关键类/函数、复杂分支提供中文注释或 docstring；不出现 TODO、占位实现、空 `pass`。 | 代码审查抽查新增/修改模块，中文注释覆盖主要公共 API 与关键流程；静态检查无占位符。 |
| P0-QA-02 | **向后兼容**：保持现有公开 API、CLI、FastAPI 路由、SSE 事件、配置字段与 54 个测试通过；新能力以默认值/可选配置接入。 | 全量 pytest 通过；现有 `ReActAgent` 构造与 `stream/run`、`Tool`/`ToolRegistry`、`build_agent`/`BuiltAgent`、`/api/chat/stream`、`/api/tasks*`、CLI 子命令不被破坏；如因需求明确变更测试，需在测试报告说明。 |
| P0-QA-03 | **配置与文档**：新增配置项在 `config.py`、`config.example.yaml`、README 中提供中文说明和默认值；日志不泄露凭据、完整提示词或用户消息。 | 示例配置可被 `load_config` 加载；新增配置均有默认值；日志脱敏测试或审查通过；MCP/Skill 可选依赖缺失时有明确错误或降级说明。 |
| P0-QA-04 | **自动化测试**：新增能力具备单元/集成测试，不依赖真实模型或外部网络；覆盖关键成功与失败路径。 | 覆盖解析别名、监听参数回退、dedup、租约竞争/接管、动态周期、超时/重试/取消、终态仅一次、重启恢复、PromptSection、工具中间件、MCP 命名空间/按需/重连、Skill 渐进披露、Hook；全量测试通过。 |

#### P1：Should have（后续迭代优先）

| ID | 需求 | 可度量验收标准 |
| --- | --- | --- |
| P1-LT-01 | **非轮询监听扩展**：为回调/webhook、事件订阅、消息队列提供监听适配接口，轮询作为默认实现。 | 至少定义统一监听适配器接口与 1 个模拟适配器测试；不影响现有轮询链路。 |
| P1-LT-02 | **策略与并发保护增强**：支持动态更新终态集合、重试退避策略，以及 fencing token/版本号防止过期租约旧实例覆盖新状态。 | 旧实例在租约过期后的写入被拒绝或有明确版本冲突记录；动态终态更新测试通过。 |
| P1-HF-01 | **权限/审批/沙箱中间件**：通过 pre-execute 中间件支持 allow/deny/require-approval 策略，默认不阻断。 | 配置策略后可在工具执行前拒绝或标记待审批；默认配置行为不变。 |
| P1-HF-02 | **动态刷新**：MCP 工具清单变化刷新、Skill 文件变更重载、能力目录增量同步。 | 模拟工具/文件变化后可刷新注册表或能力目录，且不产生重复工具名。 |
| P1-HF-03 | **插件配置与示例**：支持通过配置启用/禁用/排序插件，并提供 1 个中文注释完整的示例插件。 | 示例插件可被配置加载并影响提示词或工具流水线；配置错误有明确提示。 |
| P1-OPS-01 | **可观测性**：记录任务恢复数、重复注册抑制数、重复通知抑制数、轮询次数、租约接管数等指标与结构化日志。 | 关键事件有日志/计数；日志不含凭据与完整消息正文。 |

#### P2：Nice to have（可选）

| ID | 需求 | 可度量验收标准 |
| --- | --- | --- |
| P2-ST-01 | **更多任务存储实现**：提供 JSON 文件、Redis 或关系数据库示例实现。 | 至少 1 个额外实现通过 `AsyncTaskStore` 接口契约测试。 |
| P2-EXT-01 | **终态事件适配示例**：提供事件总线、通知中心、审计系统等适配器示例。 | 示例适配器可注入并完成一次终态投递测试。 |
| P2-AGENT-01 | **高级 Agent 扩展**：子智能体/团队、计划/待办、上下文压缩等能力以插件方式扩展。 | 提供设计接口或原型，不影响默认 ReAct 链路。 |
| P2-UI-01 | **任务中心界面**：在现有 Web 页面增加任务列表与状态查看（可选）。 | 不改变现有聊天 SSE 契约；可作为独立页面或面板。 |

### UI Design Draft

本项目当前是**后端/CLI 为主**的 Agent 工程，本次重构不新增独立 UI：

- 保持现有浏览器聊天页面与 SSE 流式输出不变；
- 任务状态继续通过 `GET /api/tasks`、`GET /api/tasks/{id}`、`POST /api/tasks/{id}/cancel`、`GET /api/tasks/{id}/result` 与 CLI `tasks` 暴露；
- 新增的 MCP 命名空间、Skill 目录/加载结果、插件配置通过配置文件和日志/API 可观察，不要求前端改版；
- 任务中心界面列为 P2 可选。

### Open Questions

1. **MCP 命名空间默认策略**：是否默认启用 `mcp__<server>__<tool>`，还是通过配置开启以完全兼容现有工具名与测试？建议默认提供兼容开关，由架构师确认。
2. **ERROR 与 FAILED 状态映射**：专利将内部错误描述为 `ERROR`，现有实现使用 `FAILED`。是否在任务记录中新增 `ERROR` 终态并保留 `FAILED` 兼容映射，还是统一 `FAILED` + `error.code`？
3. **插件发现方式**：仅支持代码注册/`build_agent` 参数，还是需要配置文件列出插件模块、甚至 Python entry point 自动发现？
4. **Skill 来源与优先级**：flat `.md` 与目录包同名冲突时的优先级规则；`/skill-name` 是否同时支持 CLI 和 HTTP API？
5. **动态轮询周期优先级**：监听结果返回的新周期是否覆盖任务原有 `pollIntervalSeconds` 和 contract policy 默认值？建议以最新监听结果为准。
6. **非轮询监听范围**：本次是否只提供抽象适配器（P1），还是需要实际实现 webhook/消息队列投递？
7. **规模与性能目标**：未给出任务数量、并发轮询频率与多实例规模；默认按单机 SQLite + 中等规模设计，是否需补充明确 SLA？
