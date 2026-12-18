"""Agent 对外协议。

API、CLI 和工厂只需要依赖这个最小接口，而不必依赖具体的 LangGraph 实现。
测试也可以通过实现 ``stream()`` / ``run()`` 的 FakeAgent 直接替换真实 Agent。
"""

from typing import Any, AsyncIterator, Dict, List, Optional, Protocol, Set

from ..events import AgentEvent
from ..tools import ToolRegistry


class StreamingAgent(Protocol):
    """可流式输出事件的 Agent 抽象接口。"""

    # API 层的 ``/api/tools`` 会读取该属性；这里声明它避免调用未知属性。
    tools: ToolRegistry

    def stream(
        self,
        messages: List[Dict[str, Any]],
        *,
        additional_instructions: str = "",
        allowed_tool_names: Optional[Set[str]] = None,
    ) -> AsyncIterator[AgentEvent]:
        """异步迭代本轮 Agent 运行过程中产生的事件。"""

        ...

    async def run(
        self,
        messages: List[Dict[str, Any]],
        *,
        additional_instructions: str = "",
        allowed_tool_names: Optional[Set[str]] = None,
    ) -> str:
        """运行到结束并只返回最终文本回答。"""

        ...
