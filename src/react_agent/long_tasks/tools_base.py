"""工具结果的最小结构协议。

仅描述观察器读取的字段，不在导入时依赖完整 ToolRegistry、模型或运行时。
"""
from __future__ import annotations

from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class ToolResultProtocol(Protocol):
    """宿主调用结果；ok 只反映调用层成功，仍需单独检查 MCP 错误标记。"""

    ok: bool
    value: Any
    error: str | None
