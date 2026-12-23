# Agent Runtime 系统设计

## 1. 设计原则

系统采用一个运行时入口、一套能力装配和两张 LangGraph 执行图。Agent 模式属于当前请求状态，由用户消息意图推断。配置只提供模型、工具、Skill、提示词、运行限制和资源策略。

系统不保留独立 Agent 门面，也不在配置中固定执行模式。所有入口都使用相同的 Runtime 生命周期和事件流。

## 2. 运行链路

```mermaid
flowchart LR
    UI[浏览器 / FastAPI / CLI] --> CHAT[ChatService]
    CHAT --> CTX[RuntimeContext]
    CTX --> RT[AgentRuntime]
    RT --> ENG[AgentEngine]
    ENG --> ROUTE[infer_strategy]
    ROUTE --> REACT[ReAct Graph]
    ROUTE --> PLAN[Plan-and-Execute Graph]
    REACT --> TOOLS[ToolRegistry]
    PLAN --> TOOLS
    TOOLS --> EVENTS[AgentEvent]
    EVENTS --> UI
```

## 3. 核心模块

| 模块 | 职责 |
| --- | --- |
| `factory.py` | 装配模型、工具、Skill、MCP、插件、记忆和 Runtime |
| `runtime/lifecycle.py` | 管理 RuntimeContext、资源启停、并发流和权限管理器 |
| `runtime/manager.py` | 按配置路径缓存、刷新和替换 Runtime |
| `agent/engine.py` | 编译两张图，选择当前图并转发事件 |
| `agent/routing.py` | 根据最近用户消息推断执行策略 |
| `agent/graph.py` | 定义 ReAct 和 Plan-and-Execute 图拓扑 |
| `agent/nodes.py` | 实现准备、规划、模型、工具、汇总和完成节点 |
| `chat/service.py` | 组织会话锁、记忆上下文、能力路由、权限和结果持久化 |
| `permissions.py` | 管理会话审批请求和决定 |
| `admin/skill_preview.py` | 对 Markdown 和 ZIP Skill 执行只读安全预览 |

## 4. 策略路由

`infer_strategy` 的输入是消息列表，函数只查找最后一条 `role=user` 消息。以下结构信号会进入计划图。

- 研究、比较、规划和方案表达
- 明确的分阶段或编号步骤
- 操作表达与范围、筛选条件同时出现
- 部分较长的英文多步操作表达

路由器不读取领域名称。磁盘、文件、代码、数据和配置在路由层没有特殊待遇。

## 5. ReAct 图

```text
prepare -> call_model -> complete
                     \\-> execute_tools -> call_model
                     \\-> limit_reached
```

模型返回工具调用时进入工具节点。工具执行完成后返回模型节点，直到模型给出文本或达到步骤上限。

## 6. Plan-and-Execute 图

```text
prepare -> plan -> plan_step -> call_model
                                  \\-> execute_tools -> call_model
                                  \\-> next_plan_step -> plan_step
                                  \\-> synthesize -> call_model -> complete
```

规划阶段使用无工具模型请求生成有限步骤。每个计划步骤使用普通工具循环执行。汇总阶段关闭工具，只根据本轮步骤结果生成最终答案。

计划、计划结果和规划阶段字段只存在 `AgentState`，不会写入普通会话历史。

## 7. 会话上下文

`ChatService` 先追加当前用户消息，再检索历史记忆。检索结果会移除与当前消息相同的条目，并把当前消息放到上下文最后。助手历史只用于相关记忆判断，不会在当前轮没有新结果时直接充当最终答案。

## 8. 权限边界

聊天页面通过会话权限接口设置权限模式。请求开始时将模式冻结到 `RuntimeContext.permission_mode`。`ToolRegistry` 在调用处理函数前读取当前请求上下文，并由 `ApprovalManager` 校验审批决定。页面状态、模型提示词和工具参数都不能绕过这一边界。

## 9. 资源生命周期

1. `factory.assemble_runtime()` 创建完整装配结果。
2. `AgentRuntime.start()` 恢复长任务并标记运行状态。
3. 请求进入时增加活动计数，并绑定 RuntimeContext。
4. 请求结束时减少活动计数。
5. `AgentRuntime.stop()` 拒绝新请求，等待活动流退出，再关闭长任务管理器、MCP、任务库和记忆库。

## 10. 配置结构

模型配置只使用 `models.active` 和 `models.presets`。`AppConfig.model` 是当前选中模型的只读运行时投影，不是 YAML 配置字段。

Agent 配置只包含系统提示词、执行步数、规划步数、记忆和能力路由参数。执行模式和权限模式都不属于配置。
