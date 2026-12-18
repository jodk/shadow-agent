"""长任务的两个确定性 LangGraph 图；节点本身不调用模型。

WATCH：校验契约、交接令牌、检查前置条件，调用 MCP 后归一化状态并验证
证据。只有通过验证的终态才进入锁定节点，非终态在处理节点安排下次轮询。
WAKEUP：领取、投递、确认或重试。恢复以仓库状态为准，不依赖内存中的图。
"""

from __future__ import annotations

from typing import Any, Callable, TypedDict

from langgraph.graph import END, START, StateGraph


class WatchState(TypedDict, total=False):
    user_id: str
    conversation_id: str
    task_id: str
    now: float
    task: dict[str, Any]
    contract: dict[str, Any]
    conn_ctx: dict[str, Any] | None
    watch_tool: str
    watch_args: dict[str, Any]
    result: Any
    terminal_state: str
    state_version: Any
    evidence: dict[str, Any]
    proof_chain: Any
    terminal_pending: bool
    lock_result: Any
    done: bool


class WakeupState(TypedDict, total=False):
    user_id: str
    conversation_id: str
    wakeup_id: str
    now: float
    wakeup: dict[str, Any]
    payload: dict[str, Any]
    delivered: bool
    acked: bool
    error: Any
    done: bool


def _route_continue(next_node: str) -> Callable[[dict[str, Any]], str]:
    def route(state: dict[str, Any]) -> str:
        return "done" if state.get("done") else "next"

    route.__name__ = f"route_continue_{next_node}"
    return route


def _route_terminal(state: dict[str, Any]) -> str:
    return "terminal" if state.get("terminal_pending") else "done"


def _route_wakeup(state: WakeupState) -> str:
    # 已收到宿主 ACK 的任务只差本地完成事务；重放投递可能触发额外外部副作用。
    if state.get("done"):
        return "done"
    return "complete" if state.get("acked") else "deliver"


def _route_delivered(state: dict[str, Any]) -> str:
    if state.get("done"):
        return "done"
    return "delivered" if state.get("delivered") else "failed"


def build_watch_graph(manager: Any) -> Any:
    """编译 WATCH 图，所有副作用由持有仓库的管理器统一执行。"""
    graph = StateGraph(WatchState)
    graph.add_node("validate_contract", manager.watch._watch_validate_contract)
    graph.add_node("acquire_token", manager.watch._watch_acquire_token)
    graph.add_node("check_preconditions", manager.watch._watch_check_preconditions)
    graph.add_node("call_watch", manager.watch._watch_call_tool)
    graph.add_node("process_result", manager.watch._watch_process_result)
    graph.add_node("lock_terminal", manager.watch._watch_lock_terminal)

    graph.add_edge(START, "validate_contract")
    graph.add_conditional_edges(
        "validate_contract",
        _route_continue("acquire_token"),
        {"done": END, "next": "acquire_token"},
    )
    graph.add_conditional_edges(
        "acquire_token",
        _route_continue("check_preconditions"),
        {"done": END, "next": "check_preconditions"},
    )
    graph.add_conditional_edges(
        "check_preconditions",
        _route_continue("call_watch"),
        {"done": END, "next": "call_watch"},
    )
    graph.add_conditional_edges(
        "call_watch",
        _route_continue("process_result"),
        {"done": END, "next": "process_result"},
    )
    graph.add_conditional_edges(
        "process_result",
        _route_terminal,
        {"terminal": "lock_terminal", "done": END},
    )
    graph.add_edge("lock_terminal", END)
    return graph.compile()


def build_wakeup_graph(manager: Any) -> Any:
    """编译 WAKEUP 图，显式区分首次投递和 ACK 后中断恢复。"""
    graph = StateGraph(WakeupState)
    graph.add_node("prepare_wakeup", manager.delivery._wakeup_prepare)
    graph.add_node("deliver_wakeup", manager.delivery._wakeup_deliver)
    graph.add_node("complete_wakeup", manager.delivery._wakeup_complete)
    graph.add_node("fail_wakeup", manager.delivery._wakeup_fail)

    graph.add_edge(START, "prepare_wakeup")
    graph.add_conditional_edges(
        "prepare_wakeup",
        _route_wakeup,
        {"done": END, "deliver": "deliver_wakeup", "complete": "complete_wakeup"},
    )
    graph.add_conditional_edges(
        "deliver_wakeup",
        _route_delivered,
        {"done": END, "delivered": "complete_wakeup", "failed": "fail_wakeup"},
    )
    graph.add_edge("complete_wakeup", END)
    graph.add_edge("fail_wakeup", END)
    return graph.compile()


__all__ = [
    "WatchState",
    "WakeupState",
    "build_watch_graph",
    "build_wakeup_graph",
]
