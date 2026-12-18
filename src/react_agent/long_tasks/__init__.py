"""异步 MCP 长任务内核的惰性公共入口。

提名、状态归一化和证明链都是独立的纯逻辑。按需导入可以避免调用这些
模块时提前加载调度图、MCP SDK、接口层或其他宿主依赖。
"""
from __future__ import annotations

from importlib import import_module
from typing import Any

__all__ = [
    "AsyncMCPTaskManager",
    "AsyncTaskStore",
    "SQLiteTaskStore",
    "parse_async_task_submission",
    "parse_submission",
]


def _load(name: str) -> Any:
    """只解析明确导出的对象；未知属性遵循 Python 模块查找约定。"""
    if name in {"parse_async_task_submission", "parse_submission"}:
        module = import_module("react_agent.long_tasks.nominator")
        return getattr(module, name)
    if name in {"AsyncTaskStore", "SQLiteTaskStore"}:
        module = import_module("react_agent.long_tasks.store")
        return getattr(module, name)
    if name == "AsyncMCPTaskManager":
        module = import_module("react_agent.long_tasks.manager")
        return getattr(module, name)
    raise AttributeError(name)


def __getattr__(name: str) -> Any:
    """首次访问时解析并缓存对象，后续访问复用同一份类或函数。"""
    value = _load(name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    """让尚未触发惰性导入的公共对象也可被调试器和自动补全发现。"""
    return sorted({*globals(), *__all__})
