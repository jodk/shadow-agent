"""请求局部上下文。Runtime 负责绑定，Agent 与扩展只读取快照。"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Iterator

if TYPE_CHECKING:
    from .tools.base import Tool, ToolRegistry


@dataclass
class _Request:
    context: dict[str, Any]
    # 图内各节点可能分属不同 asyncio 任务，但继承同一份请求私有的授权集合。
    # 工具权限独立于用户可提交的字典，不能通过构造同名字段获得。
    grants: set[tuple[ToolRegistry, Tool]] | None = field(default_factory=set)
    event_emitter: Any = None


_request: ContextVar[_Request | None] = ContextVar("react_agent_request", default=None)


@contextmanager
def request_scope(context: dict[str, Any], *, event_emitter: Any = None) -> Iterator[None]:
    """为当前执行链绑定请求，嵌套调用、异常和取消时均恢复外层上下文。"""
    request = _Request(deepcopy(context), event_emitter=event_emitter)
    token = _request.set(request)
    try:
        yield
    finally:
        # reset 只恢复当前任务。显式撤销共享对象，防止延迟执行的子任务沿用旧授权。
        request.grants = None
        request.context.clear()
        _request.reset(token)


def current_request_context() -> dict[str, Any]:
    """返回独立副本，防止扩展修改其他节点所见的请求。未绑定时返回空字典。"""
    request = _request.get()
    return deepcopy(request.context) if request else {}


def _tool_grants() -> set[tuple[ToolRegistry, Tool]] | None:
    """仅供注册表在当前请求内核对和记录已加载的工具对象。"""
    request = _request.get()
    return request.grants if request else None


def current_event_emitter() -> Any:
    """返回当前 Agent 图的事件桥，供工具层发出审批事件。"""

    request = _request.get()
    return request.event_emitter if request else None
