# Harness 与 Runtime 设计

Harness 扩展只负责注册 Prompt、Hook、Middleware、Tool、MCP、Skill 和长任务观察器。它们通过 `CapabilityRegistry` 和 `ToolRegistry` 进入统一 Runtime。

```text
RuntimeAssembly
  ├─ AgentEngine
  ├─ ToolRegistry
  ├─ SkillLoader / CapabilityRouter
  ├─ PromptComposer / HookManager
  ├─ MCP providers
  ├─ SQLiteMemory
  └─ LongTask manager

AgentRuntime
  ├─ RuntimeContext binding
  ├─ lifecycle
  └─ stream / run
```

Agent 引擎只依赖模型、工具注册表和 Harness 组件。API、记忆、管理台和长任务存储不进入 Agent 节点内部。运行时能力的选择发生在当前请求，权限检查发生在工具执行边界。
