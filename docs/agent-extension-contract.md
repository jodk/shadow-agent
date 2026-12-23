# Agent 扩展契约

## Runtime

新代码通过 `AgentRuntime` 执行请求。装配结果由 `RuntimeAssembly` 表示，执行引擎位于 `RuntimeAssembly.engine`。

```python
runtime = await build_runtime(config, base_dir)
try:
    answer = await runtime.run(messages, context=runtime_context)
finally:
    await runtime.stop()
```

Web、CLI 和测试都使用同一 Runtime 执行路径。应用入口通过 `create_app(runtime=runtime)` 注入已经装配的 Runtime。

## 工具

所有工具进入 `ToolRegistry`。工具执行会检查本轮白名单、参数、权限模式和审批状态，然后才调用处理函数。工具的后置观察器可以登记长任务，不能依赖最终回答文本恢复任务状态。

## Skill

Skill 可以来自可信目录、内联配置或管理台上传的 Markdown 和 ZIP 预览。ZIP 预览只读取内存数据，包内代码不会执行。Skill 正文通过能力路由按本轮需要注入模型。

## MCP

MCP 工具进入统一的 `ToolRegistry`。每个 Provider 由 RuntimeAssembly 管理连接生命周期，连接上下文不会进入公开响应。

## 权限

权限模式由聊天页面按会话选择。`full_access` 直接执行工具，`ask_for_approval` 在处理函数前等待同一会话的批准。权限值通过 `RuntimeContext.permission_mode` 传播到工具执行边界。

## 生命周期

`AgentRuntime.start()` 负责启动和可选的长任务恢复。`AgentRuntime.stop()` 先停止接收新请求，等待活跃流结束，再按逆序释放任务管理器、MCP Provider、任务库和记忆。
