"""Agent 运行过程中传递的最小事件对象。

事件是解耦 API、CLI 和 Agent 核心的关键：Agent 只产生 ``AgentEvent``，
至于事件最终打印到终端、编码成 SSE，还是由测试收集，由调用方决定。
"""

from dataclasses import dataclass, field
from typing import Any, Dict


@dataclass
class AgentEvent:
    """``dataclass`` 会自动生成 __init__ 等样板代码。

    ``default_factory=dict`` 为每个事件创建独立字典，避免多个实例共享可变默认值。
    """

    type: str
    data: Dict[str, Any] = field(default_factory=dict)
"""Agent 运行过程中的事件数据结构。"""
