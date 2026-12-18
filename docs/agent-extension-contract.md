# Agent 扩展契约

## 插件

插件可以继续导出 `PLUGIN`、`create_plugin()` 或模块级 `register(registry)`。`PluginRegistry` 负责收集 Prompt、Middleware、Hook、Tool、MCP、Skill 和长任务观察器；运行时快照只返回元数据。

## 工具

所有工具进入 `ToolRegistry`。工具名称必须唯一；`unregister()`、`replace()` 和 `snapshot()` 用于运行期管理。工具真正执行仍经过 `ToolPipeline` 和 post-call observer。

## Skill

SkillLoader 负责解析 `SKILL.md`、frontmatter、`skill.yaml` 和 Python 工具；CapabilityCatalog 负责渐进式检索与正文按需加载。Skill 正文不会因为注册到目录就自动全部发送给模型。

## MCP

MCP 工具默认采用 `mcp__<server>__<tool>` 命名空间；旧别名是否暴露由 Server 配置控制。Provider 的连接上下文由 Agent 侧捕获，长任务调度器不自行读取凭据或环境变量。

## 兼容性

以下调用继续有效：

```python
built = await build_agent(config, base_dir)
built.agent
built.providers
built.task_manager
```

新代码可以使用 `built.runtime`、`built.start()`、`built.close()` 或 `AgentManager`。所有新增和修改的核心代码使用中文注释和 docstring，便于团队继续维护。
