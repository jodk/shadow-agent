# Runtime 与插件运行架构

## 运行架构

```mermaid
flowchart LR
  A[API / CLI] --> C[ChatService]
  C --> R[AgentRuntime]
  R --> E[AgentEngine]
  E --> Q[infer_strategy]
  Q --> G1[ReAct Graph]
  Q --> G2[Plan-and-Execute Graph]
  G1 --> T[ToolRegistry]
  G2 --> T
  T --> P[Permission / Approval]
  T --> W[Long Task Observer]
  W --> S[SQLite Task Store]
  C --> M[SQLite Memory]
```

`factory.assemble_runtime()` 创建 `RuntimeAssembly`，其中包含模型、工具、Skill、MCP、记忆和长任务资源。`AgentRuntime` 绑定装配结果，负责启动、停止、请求计数、权限管理器和统一执行入口。

## 请求流程

1. `POST /api/chat/stream` 交给 `ChatService.stream()`。
2. `ChatService` 取得会话锁并保存当前用户消息。
3. 记忆服务召回背景，并把当前用户消息重新放到上下文末尾。
4. 能力路由选择当前请求可以使用的 Skill 和工具。
5. `ChatService` 创建 `RuntimeContext`，其中包含 request id、会话 id、工具白名单和权限模式。
6. `AgentRuntime.stream()` 调用 `RuntimeAssembly.engine.stream()`。
7. `AgentEngine` 根据当前用户意图选择图并输出事件。
8. `ChatService` 只保存当前轮的助手结果。

## Agent 策略

ReAct 图适合直接问答和单次工具调用。Plan-and-Execute 图适合有依赖的多阶段任务。

路由只判断任务结构。

- 明确的调研、比较、规划和分阶段表达进入规划。
- 先后连接词和编号步骤进入规划。
- 操作表达同时带有范围、筛选或结果约束时进入规划。
- 短问题保持 ReAct。

路由不读取磁盘、文件、删除或其他业务领域名单。`agent.max_plan_steps` 只限制计划长度，不能固定本轮策略。

## 权限

聊天页的权限菜单保存会话级选择。

```text
Full access -> permission_mode=full_access
Ask for approval -> permission_mode=ask_for_approval
```

本轮请求通过 `RuntimeContext.permission_mode` 进入 `request_scope`。`ToolRegistry` 在调用处理函数前执行最终权限判断。审批请求必须由相同会话决定，重复决定会被拒绝。

## Skill 和 MCP

能力注册只表示资源可用。`CapabilityRouter` 决定本轮暴露的 Skill、工具和说明。工具仍需要通过 `ToolRegistry` 的白名单、参数、权限和 Hook 检查。

Skill 管理台支持 Markdown 和 ZIP 预览。ZIP 只允许一个 UTF-8 Markdown 技能文件，禁止路径穿越、加密文件和符号链接。预览内容只在内存中解析，确认保存后才写入配置。

## 长任务

工具调用后的长任务由观察器识别，写入独立 SQLite 任务存储。WATCH、证据校验、终态锁定和 WAKEUP 不进入普通 Agent 状态图。唤醒消息通过会话幂等键写回原会话。

## 插件实操

插件可以导出 `PLUGIN`、`create_plugin()` 或模块级 `register(registry)`。插件注册 Prompt、Tool、Hook、MCP、Skill 或长任务观察器。装配时只加载配置中明确列出的可信模块。

## 代码定位

- 入口与 HTTP 服务在 `src/react_agent/api.py`
- 聊天编排在 `src/react_agent/chat/service.py`
- Runtime 和请求上下文在 `src/react_agent/runtime/lifecycle.py`
- Runtime 装配在 `src/react_agent/factory.py`
- Agent 引擎在 `src/react_agent/agent/engine.py`
- 策略路由在 `src/react_agent/agent/routing.py`
- LangGraph 拓扑在 `src/react_agent/agent/graph.py`
- 节点实现和事件在 `src/react_agent/agent/nodes.py`
- 工具边界在 `src/react_agent/tools/base.py`
