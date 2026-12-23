# myagent 新架构设计

## 1. 设计结论

项目采用单一运行入口和请求级执行上下文。

```text
FastAPI / CLI
    -> AgentRuntime
        -> AgentEngine
            -> infer_strategy(current user message)
                -> ReAct graph
                -> Plan-and-Execute graph
                    -> AgentNodes
                        -> model / ToolRegistry
```

`RuntimeAssembly` 只负责装配模型、工具、Skill、MCP、记忆和长任务资源。`AgentRuntime` 负责生命周期、请求计数、上下文绑定和执行入口。`AgentEngine` 负责图编译、策略选择和事件流。

项目不再提供独立的计划 Agent。计划能力是 `AgentEngine` 的一种按请求选择的图。

## 2. 分层职责

### 入口层

`api.py` 提供 FastAPI 路由、SSE 编码、会话接口、审批接口和任务查询。`cli.py` 使用同一个 Runtime 装配和执行入口。入口层不直接持有裸 Agent。

### 应用层

`chat/service.py` 编排一轮问答。它管理会话锁、记忆检索、能力路由、权限快照、RuntimeContext、事件流和结果写入。

### Runtime 层

`runtime/lifecycle.py` 定义 `AgentRuntime`、`RuntimeContext` 和 `CapabilityRegistry`。

- `AgentRuntime.start()` 和 `stop()` 管理资源生命周期。
- `AgentRuntime.stream()` 是唯一的流式执行入口。
- `AgentRuntime.run()` 是统一的非流式执行入口。
- `RuntimeContext.bind()` 把当前请求绑定到工具和长任务观察器。
- 权限模式只从 `RuntimeContext.permission_mode` 读取。

### Agent 层

`agent/engine.py` 是执行引擎。

- `build_react_graph()` 构建直接推理和工具循环。
- `build_plan_and_execute_graph()` 构建规划、分步执行和汇总流程。
- `routing.py` 只根据最近一条用户消息判断任务结构。
- `nodes.py` 负责 Prompt、模型、工具、计划事件和最终回答。
- `state.py` 只保存本轮可序列化状态。

### 能力和工具层

能力路由决定本轮向模型暴露哪些 Skill、工具和说明。`ToolRegistry.execute()` 是最终的权限检查边界。MCP、REST、Python 工具统一进入注册表。

### 存储和后台任务

SQLiteMemory 保存会话原文和用量。长任务使用独立的任务存储、租约、证据校验和唤醒流程，不把长任务状态塞进普通 Agent 图。

## 3. 通用策略路由

路由输入只取最近一条 `role=user` 消息。助手历史、旧计划和旧工具结果不能改变本轮模式。

路由按以下结构判断。

1. 明确的研究、比较、规划或分阶段表达进入规划。
2. 先后连接词和编号步骤表达多个依赖阶段时进入规划。
3. 操作表达和范围、筛选或结果约束同时出现时进入规划。
4. 短问题和单次直接请求保持 ReAct。

规则只表达任务结构。规则不包含磁盘、文件、删除或其他业务对象名单。

## 4. Plan-and-Execute 图

```text
START
  -> prepare
  -> plan
  -> plan_step
  -> call_model
       -> execute_tools -> call_model
       -> next_plan_step -> plan_step
       -> synthesize -> call_model -> complete
  -> END
```

规划调用不暴露业务工具。每个计划步骤使用当前步骤指令执行，工具结果回到模型继续处理。最后的汇总调用清空工具 Schema，只根据本轮计划结果生成用户可见答案。

计划长度受 `max_plan_steps` 限制。工具调用次数受 `max_steps` 限制。任何阶段失败都会发出当前请求的错误事件并结束本轮。

## 5. 当前轮次隔离

`ChatService` 先保存当前用户消息，再构建记忆上下文。构建完成后移除重复的当前消息并重新追加一份到末尾。

```text
历史背景
历史背景
当前用户消息
```

图内的计划步骤和汇总指令只存放在本轮 `AgentState.conversation`。它们不会写入会话记忆。最终助手消息只使用本次 `assistant_completed` 事件的内容。

## 6. 权限流程

```text
页面权限菜单
    -> PUT /api/sessions/{id}/permissions
    -> ChatService 会话权限状态
    -> RuntimeContext.permission_mode
    -> request_scope
    -> ToolRegistry.execute
    -> ApprovalManager
    -> Tool.handler
```

默认模式是 `full_access`，它是聊天服务的固定安全默认值，不属于 YAML 配置。页面选择会话模式后，后续请求携带该会话的权限快照。

## 7. Skill ZIP 流程

```text
页面选择 .md 或 .zip
    -> base64 或 UTF-8 JSON
    -> POST /api/admin/skills/preview
    -> 请求大小检查
    -> ZIP 安全检查
    -> Markdown 头和正文检查
    -> 返回可编辑草稿
    -> 管理员保存配置后才生效
```

预览接口不执行代码、不加载模块、不写入 Skill 目录。ZIP 只允许一个 Markdown 技能文件，辅助文件只参与完整性和大小检查。

## 8. 当前入口约束

调用方统一使用 `AgentRuntime`。Runtime 持有 `RuntimeAssembly.engine`，应用通过 `create_app(runtime=...)` 注入已经装配好的运行时。Agent 策略由当前用户消息推断，权限模式由聊天会话选择。
