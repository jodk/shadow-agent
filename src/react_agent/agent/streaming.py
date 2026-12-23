"""Agent 事件桥接层。

职责边界
========

LangGraph 节点在运行过程中会产生大量过程事件（模型开始、文本增量、工具开始、
工具结束等）。节点运行在 LangGraph 自己的异步任务里，不能直接把事件 ``yield``
给外层的 ``agent.stream()`` 异步生成器。

本模块用 ``asyncio.Queue`` 在两者之间搭一座桥：

    节点（生产者） --emit()--> EventBridge 队列 --iter_events()--> AgentEngine.stream()

这样做的优点：

1. 节点只依赖很小的 ``EventEmitter`` 协议，不需要知道调用方是 FastAPI SSE、
   命令行还是测试；
2. 外层迭代器可以实时收到 ``assistant_delta``，不必等整个 LangGraph 执行完毕；
3. 队列本身是标准库能力，兼容 Python 3.9+，不依赖特定版本的 LangGraph
   contextvar 流式 API。
"""

import asyncio
from typing import Any, AsyncIterator, Dict, Mapping, Optional, Protocol

from ..events import AgentEvent


# 放在 LangGraph config["configurable"] 中的键名。
# 使用语义化键名而不是直接传一个位置参数，便于后续增加其他运行时依赖。
EVENT_EMITTER_CONFIG_KEY = "event_emitter"

# 队列结束哨兵：图执行结束时放入队列，通知消费者安全退出循环。
# 使用模块级唯一的 object() 实例，避免和真实事件对象混淆。
_QUEUE_DONE = object()


class EventEmitter(Protocol):
    """节点向外部发射事件所需的最小接口。

    节点只需要调用 ``emit(event_type, data)``，不关心事件最终被写入队列、
    日志还是测试列表。这属于“依赖倒置”：高层节点依赖抽象协议，而不是
    具体的队列实现。
    """

    def emit(self, event_type: str, data: Optional[Dict[str, Any]] = None) -> None:
        """发射一个 ``AgentEvent``。"""

        ...


class EventBridge:
    """实现 ``EventEmitter``，并把事件异步暴露给外部消费方。

    同时实现：
    - ``emit()``：供 LangGraph 节点同步调用，非阻塞入队；
    - ``iter_events()``：供 ``AgentEngine.stream()`` 异步迭代；
    - ``close()``：图执行结束时关闭队列。
    """

    def __init__(self) -> None:
        # asyncio.Queue 是线程安全的单事件循环队列；所有节点都在同一个事件循环
        # 中运行，因此 put_nowait / await get 即可完成生产消费。
        self._queue: "asyncio.Queue[Any]" = asyncio.Queue()

    def emit(self, event_type: str, data: Optional[Dict[str, Any]] = None) -> None:
        """将事件包装成 ``AgentEvent`` 并立即放入队列。"""

        # 复制一份 data，防止节点后续修改同一个字典影响已经入队的事件快照。
        self._queue.put_nowait(AgentEvent(event_type, dict(data or {})))

    def close(self) -> None:
        """通知消费者事件流结束。重复调用不会抛出异常。"""

        self._queue.put_nowait(_QUEUE_DONE)

    async def iter_events(self) -> AsyncIterator[AgentEvent]:
        """异步迭代队列中的事件，直到收到结束哨兵。"""

        while True:
            item = await self._queue.get()
            if item is _QUEUE_DONE:
                return
            yield item


def get_event_emitter(config: Optional[Mapping[str, Any]]) -> Optional[EventEmitter]:
    """从 LangGraph 节点的 ``config`` 中读取本轮事件发射器。

    LangGraph 会把 ``graph.ainvoke(..., config=...)`` 中的 ``configurable``
    原样传给每个节点。找不到发射器时返回 ``None``，节点会安静地跳过事件输出。
    这让节点可以在单元测试中脱离事件循环单独调用，也不会把“可观测性”变成
    核心业务逻辑的硬依赖。
    """

    if not config:
        return None
    configurable = config.get("configurable") or {}
    emitter = configurable.get(EVENT_EMITTER_CONFIG_KEY)
    if emitter is None or not hasattr(emitter, "emit"):
        return None
    return emitter


def emit_event(
    config: Optional[Mapping[str, Any]],
    event_type: str,
    data: Optional[Dict[str, Any]] = None,
) -> None:
    """节点内部使用的便捷函数：有发射器就发射，没有就忽略。"""

    emitter = get_event_emitter(config)
    if emitter is not None:
        emitter.emit(event_type, data)
