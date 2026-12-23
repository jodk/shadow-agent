# Harness 能力边界

当前项目使用 `AgentRuntime` 和 `AgentEngine` 作为统一执行边界。Harness 组件提供扩展能力，不能创建第二套 Agent 调用链。

- Prompt 通过 `PromptComposer` 组合。
- Tool 通过 `ToolRegistry` 注册和执行。
- Hook 和 Middleware 通过 `HookManager`、`ToolPipeline` 运行。
- Skill 和 MCP 通过能力目录和本轮路由选择。
- 长任务通过工具后置观察器接入独立调度器。
- 页面权限选择通过 `RuntimeContext` 进入工具执行边界。

每个入口都经过 `AgentRuntime`。Agent 模式由当前用户意图自动选择，配置不固定模式。复杂任务可以使用通用 Plan-and-Execute 图，简单任务使用 ReAct 图。
