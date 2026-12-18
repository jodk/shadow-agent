# Harness Runtime 设计

## 运行时关系

```text
AgentDefinition
      |
AgentManager ---- 配置指纹缓存 ---- AgentRuntime
                                      |
             +------------------------+------------------------+
             |                         |                        |
       CapabilityRegistry        ReActAgent              LongTaskManager
       Tool/Skill/MCP/Prompt      LangGraph 循环          WATCH/WAKEUP
             |
        Plugin/Hook/Middleware
```

## 生命周期

`build_agent()` 保持兼容，是 Composition Root；它创建 `BuiltAgent` 并绑定 `AgentRuntime`。新的调用方式使用：

```python
runtime = await AgentManager().get(config_path)
answer = await runtime.run(messages, context={"user_id": "u1"})
await runtime.stop()
```

`start()` 幂等恢复持久化长任务，`stop()` 独立关闭调度器、Store 和每个 MCP Provider。某个资源关闭失败时会记录错误并继续释放其他资源。

## 上下文

`RuntimeContext` 负责请求级数据。未知字段进入 `metadata`，因此插件可以携带业务上下文而不改动核心构造函数。长任务观察器仍通过现有 `task_scope` 读取用户和对话标识，旧接口保持不变。

## 能力快照

快照只包含工具名称、描述、参数、Skill 元数据、MCP 连接状态、插件目录和 Prompt 分段名称，不包含 API Key、请求头、完整 Prompt、用户消息或工具返回正文。

## 专利长任务边界

提交工具的响应由观察器解析并持久化；调度器不调用 LLM，不读取 Session Storage，不信任工具响应中的连接凭据。Runtime 只负责在启动时恢复 WATCH/WAKEUP，在关闭时停止调度器，并保留 SQLite、租约、终态证明链和一次性唤醒能力。
