# Harness 对比与增量验收要点

## 基准与当前实现

本文件以 [`docs/runtime-upgrade.md`](./runtime-upgrade.md) 和当前代码为准，只定义本轮产品验收，不新增配置和接口承诺。当前项目已经有 LangGraph `ReActAgent`、`build_agent()`/`BuiltAgent` 兼容入口、PromptComposer、Hook/Middleware、ToolRegistry/ToolPipeline、SkillLoader、MCP Provider，以及 SQLite 长任务状态机。

当前 Runtime 的实际公共能力是：`AgentRuntime.start/stop/refresh/stream/run/health/snapshot`；`AgentManager.get(config_path, refresh=True)` 按配置内容指纹缓存或重建 Runtime，`reset/drop/clear` 负责释放缓存实例。`refresh()` 只刷新能力快照，不重连 MCP；MCP 配置变化通过 Manager 重建 Runtime。`health()` 和 `snapshot()` 只提供当前实现已有的健康与诊断信息。

长任务由 `AsyncMCPTaskManager`、SQLite Store 和观察器负责。WATCH 直接执行已登记的 MCP 工具，不调用大模型；终态按现有 WAKEUP 流程写回会话。`long_tasks.wakeup.invoke_model` 默认是 `false`，显式开启后模型只解读已投递终态，不执行工具；不对模型调用次数作严格一次承诺。

脚本入口为 `scripts/agent.sh install/init/check/start/health`：`start` 使用前台 `exec` 启动服务，`health` 只执行 HTTP 健康探测。MCP Provider 在构建 Agent 时连接；配置 `lazy_tools` 时只是先暴露工具加载入口。

## 官方方案对比

- [DeepSeek Harness README](https://github.com/deepseek-ai/deepseek-harness/blob/master/README.md) 将 Harness 定义为插件化 Agent 系统。
- [DeepSeek Harness 架构](https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/architecture.md) 描述共享上下文、插件服务、事件、Profile/Bundle，以及 Session、Prompt、Tool、Agent Loop、LLM 的分层。
- [DeepSeek Harness 工具执行流水线](https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/tool-execution-pipeline.md) 展示工具调用经过策略、Hook 和执行流水线。
- [LangChain Deep Agents 概览](https://docs.langchain.com/oss/python/deepagents/overview) 介绍规划、文件系统上下文、子 Agent 和长期记忆。
- [Deep Agents 定制](https://docs.langchain.com/oss/python/deepagents/customization) 介绍 `create_deep_agent` 的模型、Prompt、工具、Memory、Skill 等装配方式。
- [Deep Agents Skills](https://docs.langchain.com/oss/python/deepagents/skills) 采用 `SKILL.md`、摘要先载入、命中后读取正文的渐进式方式；[Subagents](https://docs.langchain.com/oss/python/deepagents/subagents) 和 [Backends](https://docs.langchain.com/oss/python/deepagents/backends) 分别提供任务隔离与可替换存储参考。

## 为什么采用混合方案

DeepSeek Harness 适合指导本项目的 Runtime 组织：把 Prompt、Tool、Skill、MCP、Plugin、Hook 放进统一装配和生命周期，减少核心 Agent 中的分支，并借鉴事件与工具流水线的扩展位置。它不能替代本项目已有的 Python/LangGraph 兼容入口，也没有成为专利长任务 WATCH、证据校验和 WAKEUP 会话投递的实现依据。

Deep Agents 适合指导能力表达：用显式配置组合 Prompt、工具、Skill、Memory 和中间件，并按需加载 Skill，降低上下文负担。它的子 Agent、文件 Backend 和默认工具循环不应直接替换现有长任务调度器。

因此最合适的路径是：保留当前 `ReActAgent`、ToolRegistry、MCP Provider、SQLite 长任务内核和旧 API；吸收 DeepSeek 的插件/事件组织方式，吸收 Deep Agents 的显式装配和 Skill 组织方式。这样既能获得灵活的 Prompt、Tool、MCP、Skill 集成，又能保持专利要求的确定性调度和现有代码兼容性。

## 增量验收条件

1. **Runtime 生命周期**：Manager 能复用同一配置对应的 Runtime；`start()` 可按现有配置恢复长任务，重复启动不重复恢复；`stop()` 释放长任务管理器、SQLite Store 和 MCP Provider；需要连接变化时由 `get(..., refresh=True)` 重建旧实例。
2. **能力装配**：Prompt、Tool、Skill、MCP 和 Plugin 均沿现有 Registry/Loader/Composer 路径进入 Agent；工具执行继续唯一经过 ToolRegistry/ToolPipeline；冲突和装配失败可定位，不能静默覆盖。
3. **MCP 事实边界**：构建阶段连接已配置 Provider；`refresh()` 不重连；`lazy_tools` 仅影响工具清单暴露方式。验收以当前连接和工具注册行为为准。
4. **长任务隔离**：提交、查询、取消、恢复和终态投递保持可用；查询不启动调度；WATCH 不调用模型；终态默认只写回原会话，并继续执行现有状态、证据、租约和 WAKEUP 约束。
5. **模型解读**：`long_tasks.wakeup.invoke_model=false` 时不进行模型唤醒；显式开启时模型只生成终态解读，不执行工具；测试记录投递结果和错误，不检查严格一次模型调用。
6. **脚本与兼容**：五个脚本子命令可执行，`start` 前台运行；旧 `build_agent()`、`BuiltAgent`、`stream/run`、任务路由和 CLI 保持可用；测试使用 fake model、fake MCP 和临时 SQLite，不依赖外网。

本轮只修改和验收上述范围；具体实现仍以 [`docs/runtime-upgrade.md`](./runtime-upgrade.md) 为准。
