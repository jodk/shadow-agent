# `sag-maker` 参考与本项目取舍

本项目参考了 `sag-maker` 中的 AgentManager、AgentRuntimeContext、Skill 管理和 MCP Runtime 设计，但没有复制业务目录。

## 已吸收的模式

- 用 `AgentDefinition` 描述 Agent 身份、配置路径、基础目录和配置指纹。
- 用 `AgentManager` 按规范化配置路径与内容摘要缓存完整 Runtime。
- 用 `RuntimeContext` 统一承载用户、会话、对话、请求和扩展变量。
- 用 `CapabilityRegistry` 汇总 Tool、Skill、MCP、Prompt 和 Plugin 快照。
- 用 `AgentRuntime.start/stop/refresh` 统一管理资源生命周期。
- 让 Prompt、Tool、MCP、Skill 和 Plugin 都可以由配置和插件装配。

## 保留的项目边界

LangGraph Agent 仍只负责模型与工具循环；`AsyncMCPTaskManager` 仍只负责专利要求的 WATCH/WAKEUP、租约、重启恢复、终态锁、证据和证明链。Runtime 只托管它们的生命周期，不把长任务状态机塞入模型节点。

MCP Provider 继续负责单个 Server 的连接和工具适配，ToolRegistry 继续负责工具执行权威，CapabilityCatalog 继续负责渐进式能力路由。这样既保持旧 API，又避免运行时控制平面和业务执行逻辑互相耦合。

## 动态刷新策略

当前 Runtime 的 `refresh()` 生成新的能力快照，适合 Prompt、插件元数据和诊断；涉及 MCP 连接、工具清单或长任务存储的结构性变化，使用 `AgentManager.get(..., refresh=True)` 构建新 Runtime，再关闭旧 Runtime。请求级执行不会直接读取 Manager 的缓存字典。

后续如果需要完全无感的热刷新，可以在 Runtime 之上增加“新实例先构建、成功后原子切换、旧实例排空后关闭”的版本管理；当前实现已经保留了该扩展边界。
