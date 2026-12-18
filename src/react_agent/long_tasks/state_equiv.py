"""将外部工具的状态词归一到调度器内部状态。

外部词表可以因连接器而异。缺失或未知状态进入 PENDING_CONFIRMATION，
附带 state_unknown 供诊断，绝不因此锁定终态或触发通知。
"""
from __future__ import annotations

import re
from typing import Any, Iterable

INTERNAL_STATES: tuple[str, ...] = (
    "SUBMITTED",
    "QUEUED",
    "RUNNING",
    "PARTIAL",
    "WAITING",
    "RETRYING",
    "SUCCEEDED",
    "FAILED",
    "CANCELED",
    "TIMEOUT",
)
TERMINAL_STATES: tuple[str, ...] = ("SUCCEEDED", "FAILED", "CANCELED", "TIMEOUT")
NON_TERMINAL_STATES: tuple[str, ...] = tuple(
    state for state in INTERNAL_STATES if state not in TERMINAL_STATES
)
PENDING_CONFIRMATION = "PENDING_CONFIRMATION"
UNKNOWN = "UNKNOWN"

TERMINAL_KIND_BY_STATE: dict[str, str] = {
    "SUCCEEDED": "success",
    "FAILED": "failure",
    "TIMEOUT": "failure",
    "CANCELED": "canceled",
}

_SYNONYMS: dict[str, str] = {
    # 成功
    "SUCCESS": "SUCCEEDED",
    "SUCCEEDED": "SUCCEEDED",
    "SUCCEED": "SUCCEEDED",
    "COMPLETE": "SUCCEEDED",
    "COMPLETED": "SUCCEEDED",
    "DONE": "SUCCEEDED",
    "FINISHED": "SUCCEEDED",
    "OK": "SUCCEEDED",
    "PASSED": "SUCCEEDED",
    # 失败
    "FAIL": "FAILED",
    "FAILED": "FAILED",
    "FAILURE": "FAILED",
    "ERROR": "FAILED",
    "ABORTED": "FAILED",
    "ABORT": "FAILED",
    "CRASHED": "FAILED",
    "DEAD": "FAILED",
    # 已取消
    "CANCEL": "CANCELED",
    "CANCELED": "CANCELED",
    "CANCELLED": "CANCELED",
    "TERMINATED": "CANCELED",
    "STOPPED": "CANCELED",
    # 超时单独归类，终态类别仍属于失败
    "TIMEOUT": "TIMEOUT",
    "TIMED_OUT": "TIMEOUT",
    "TIMEDOUT": "TIMEOUT",
    "EXPIRED": "TIMEOUT",
    "DEADLINE_EXCEEDED": "TIMEOUT",
    # 运行中
    "RUNNING": "RUNNING",
    "IN_PROGRESS": "RUNNING",
    "PROCESSING": "RUNNING",
    "EXECUTING": "RUNNING",
    "STARTED": "RUNNING",
    "ACTIVE": "RUNNING",
    # 排队、已提交或等待资源
    "QUEUED": "QUEUED",
    "QUEUE": "QUEUED",
    "PENDING": "QUEUED",
    "SUBMITTED": "SUBMITTED",
    "CREATED": "SUBMITTED",
    "ACCEPTED": "SUBMITTED",
    "WAITING": "WAITING",
    "WAITING_FOR_RESOURCE": "WAITING",
    "BLOCKED": "WAITING",
    # 部分完成并不表示任务结束
    "PARTIAL": "PARTIAL",
    "PARTIAL_DONE": "PARTIAL",
    "PARTIAL_SUCCESS": "PARTIAL",
    "PARTIALLY_COMPLETED": "PARTIAL",
    # 重试中
    "RETRYING": "RETRYING",
    "RETRY": "RETRYING",
    "RETRYABLE_ERROR": "RETRYING",
    "RETRY_WAIT": "RETRYING",
}


def canonical_external_state(value: Any) -> str:
    """折叠大小写、空白和连字符，统一后再匹配合同与内置同义词。"""
    text = str(value or "").strip().upper()
    if not text:
        return ""
    text = re.sub(r"[\s\-]+", "_", text)
    return re.sub(r"_+", "_", text).strip("_")


def _canonical_set(values: Iterable[Any] | None) -> set[str]:
    if not values:
        return set()
    if isinstance(values, (str, bytes)):
        values = [values]
    return {canonical_external_state(item) for item in values if canonical_external_state(item)}


def is_terminal_state(state: Any) -> bool:
    """仅判断已归一化的内部状态；外部词应先调用 normalize_state。"""
    return str(state or "").strip().upper() in TERMINAL_STATES


def _match_terminal(
    canonical: str,
    terminal_definition: dict[str, Any] | None,
) -> tuple[str, str] | None:
    """优先按合同分组映射，失败组中的超时仍保留独立内部状态。"""
    if not isinstance(terminal_definition, dict):
        return None
    success = _canonical_set(terminal_definition.get("success"))
    failure = _canonical_set(terminal_definition.get("failure"))
    canceled = _canonical_set(terminal_definition.get("canceled"))
    if canonical in success:
        return "SUCCEEDED", "success"
    if canonical in failure:
        mapped = "TIMEOUT" if canonical in _canonical_set(_TIMEOUT_WORDS) else "FAILED"
        return mapped, "failure"
    if canonical in canceled:
        return "CANCELED", "canceled"
    return None


_TIMEOUT_WORDS = {"TIMEOUT", "TIMED_OUT", "TIMEDOUT", "EXPIRED", "DEADLINE_EXCEEDED"}


def normalize_state(
    raw_state: Any,
    terminal_definition: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """返回结构化状态事件，保留原词供审计。

    合同优先于通用同义词，二者均未匹配时标记待确认。匹配终态只表示
    可以进入证据校验，并不替代版本比较、证据验证或数据库终态锁。
    """
    external = None if raw_state is None else str(raw_state).strip()
    canonical = canonical_external_state(raw_state)
    if not canonical:
        return {
            "state": PENDING_CONFIRMATION,
            "external": external,
            "terminal": False,
            "terminalKind": None,
            "unknown": True,
            "exception": {
                "type": "state_unknown",
                "external_state": external,
                "message": "watch response carried no recognizable state field",
            },
        }

    matched = _match_terminal(canonical, terminal_definition)
    if matched is not None:
        internal, terminal_kind = matched
        return {
            "state": internal,
            "external": external,
            "terminal": True,
            "terminalKind": terminal_kind,
            "unknown": False,
            "exception": None,
        }

    internal = _SYNONYMS.get(canonical)
    if internal is not None:
        terminal = internal in TERMINAL_STATES
        return {
            "state": internal,
            "external": external,
            "terminal": terminal,
            "terminalKind": TERMINAL_KIND_BY_STATE.get(internal),
            "unknown": False,
            "exception": None,
        }

    return {
        "state": PENDING_CONFIRMATION,
        "external": external,
        "terminal": False,
        "terminalKind": None,
        "unknown": True,
        "exception": {
            "type": "state_unknown",
            "external_state": external,
            "message": f"unrecognized external task state: {external}",
        },
    }


__all__ = [
    "INTERNAL_STATES",
    "NON_TERMINAL_STATES",
    "PENDING_CONFIRMATION",
    "TERMINAL_STATES",
    "UNKNOWN",
    "canonical_external_state",
    "is_terminal_state",
    "normalize_state",
]
