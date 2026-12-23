"""工具层公开入口。

大多数调用方只需要从这里导入 ``Tool``、``ToolRegistry`` 或 ``tool`` 装饰器，
而不需要知道具体实现位于 ``base.py`` 和 ``python.py``。
"""

from .base import Tool, ToolRegistry, ToolResult
from .python import tool

__all__ = ["Tool", "ToolRegistry", "ToolResult", "tool"]
