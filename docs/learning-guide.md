# Agent Runtime 代码阅读指南

## 1. 推荐阅读顺序

```text
API / CLI
  -> ChatService
  -> RuntimeContext
  -> AgentRuntime
  -> AgentEngine
  -> routing.infer_strategy
  -> ReAct Graph 或 Plan-and-Execute Graph
  -> AgentNodes
  -> ToolRegistry / Model
```

## 2. 先看运行入口

- `src/react_agent/api.py` 创建 FastAPI 应用并编码 SSE
- `src/react_agent/cli.py` 处理命令行入口
- `src/react_agent/chat/service.py` 组织一轮会话
- `src/react_agent/runtime/lifecycle.py` 管理 Runtime 生命周期
- `src/react_agent/factory.py` 装配所有运行依赖

## 3. 再看 Agent 图

- `src/react_agent/agent/state.py` 定义图状态
- `src/react_agent/agent/routing.py` 根据当前用户消息选择策略
- `src/react_agent/agent/graph.py` 定义两张图
- `src/react_agent/agent/nodes.py` 实现规划、模型和工具节点
- `src/react_agent/agent/engine.py` 执行图并转发事件
- `src/react_agent/agent/streaming.py` 连接图节点和外部事件流

简单问题通常走 ReAct。研究、比较、规划、编号步骤和具有范围条件的操作请求通常走计划图。路由器只关注任务结构，不关注业务领域。

## 4. 重点实验

1. 在 `tests/test_plan_execute_agent.py` 查看计划创建、步骤执行和最终汇总。
2. 在 `tests/test_chat_service.py` 查看当前轮消息去重和答案保存。
3. 在 `tests/test_permissions.py` 查看两种会话权限的工具边界。
4. 在 `tests/test_skill_preview.py` 查看 Markdown 和 ZIP 安全检查。
5. 使用假的 ChatModel 运行测试，不需要真实模型密钥。

## 5. 配置阅读

配置入口是 `models.active` 和 `models.presets`。`agent` 只保存运行限制和记忆参数。Agent 执行模式由消息推断，权限模式由聊天会话选择。
