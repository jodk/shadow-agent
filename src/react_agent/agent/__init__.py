"""基于 LangGraph 的 ReAct Agent 包。

对外只暴露稳定门面 :class:`ReActAgent` 与协议 :class:`StreamingAgent`。
调用方（``api.py``、``cli.py``、``factory.py``）只关心 ``stream()`` / ``run()``
接口，不需要知道内部由哪些 LangGraph 节点和条件边组成。

模块划分：

- ``state.py``      定义图节点之间传递的状态契约和纯函数状态工具；
- ``streaming.py``  定义事件发射协议与异步队列桥，解耦节点事件和外部迭代器；
- ``model_invoker.py`` 适配 ``ChatModel.stream`` / ``ChatModel.complete``；
- ``nodes.py``      实现各个 LangGraph 节点的单一职责逻辑；
- ``graph.py``      只负责 LangGraph 拓扑和条件边路由；
- ``runtime.py``    驱动编译后的图，并把事件流和公共 API 连接起来；
- ``protocol.py``   定义 API 层依赖的抽象 Agent 协议。
"""

from .protocol import StreamingAgent
from .runtime import ReActAgent

__all__ = ["ReActAgent", "StreamingAgent"]
