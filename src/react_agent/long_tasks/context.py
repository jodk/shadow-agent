"""在一次请求内把用户和会话身份传递给工具观察器。

长任务以用户与会话共同隔离。使用 ContextVar 而不是进程全局的当前会话，
避免并发对话覆盖彼此的投递目标；工具参数和外部响应都不参与身份解析。
"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_TASK_CONTEXT: ContextVar[dict[str, str] | None] = ContextVar(
    "react_agent_long_task_context", default=None
)


def current_task_context() -> dict[str, str]:
    """返回当前作用域的副本，观察器对副本的修改不会影响其他调用。"""
    value = _TASK_CONTEXT.get()
    if not isinstance(value, dict):
        return {}
    return dict(value)


@contextmanager
def task_scope(user_id: str = "local", conversation_id: str = "default") -> Iterator[None]:
    """在一次工具调用链中绑定原会话；无显式身份时沿用本地默认值。"""
    token = _TASK_CONTEXT.set(
        {
            "user_id": str(user_id or "local"),
            "conversation_id": str(conversation_id or "default"),
        }
    )
    try:
        yield
    finally:
        # 恢复进入前的值而不是直接清空，嵌套作用域、取消和异常均不会串会话。
        _TASK_CONTEXT.reset(token)


__all__ = ["current_task_context", "task_scope"]
