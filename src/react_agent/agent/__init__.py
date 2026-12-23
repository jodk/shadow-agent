"""基于 LangGraph 的 Agent 执行模块。

应用入口通过 ``AgentRuntime`` 调用本模块的内部 ``AgentEngine``。

模块划分：

- ``state.py``      定义图节点之间传递的状态契约和纯函数状态工具；
- ``streaming.py``  定义事件发射协议与异步队列桥，解耦节点事件和外部迭代器；
- ``model_invoker.py`` 适配 ``ChatModel.stream`` / ``ChatModel.complete``；
- ``nodes.py``      实现各个 LangGraph 节点的单一职责逻辑；
- ``graph.py``      只负责 LangGraph 拓扑和条件边路由；
- ``engine.py``     驱动编译后的图，并根据当前消息选择执行策略。
"""

from .engine import AgentEngine
from .checkpoint import AgentCheckpointStore

__all__ = ["AgentCheckpointStore", "AgentEngine"]
