"""WATCH 与 WAKEUP 共用的时间、状态、租约和标识规则，不依赖调度器或仓库。"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any

from .payload import sha256_hex

TERMINAL_STATES = frozenset(
    {
        "SUCCEEDED",
        "SUCCESS",
        "COMPLETED",
        "DONE",
        "FAILED",
        "ERROR",
        "CANCELLED",
        "CANCELED",
        "TERMINATED",
        "TIMEOUT",
    }
)


def iso(now: float | None = None) -> str:
    """按 UTC 毫秒精度记录时间，未指定时取当前时钟。"""
    now_ts = time.time() if now is None else float(now)
    return datetime.fromtimestamp(now_ts, tz=timezone.utc).isoformat(timespec="milliseconds")


def number(value: Any, default: float = 0.0) -> float:
    """兼容数值字符串，布尔值、空值和无效格式回退到默认值。"""
    if isinstance(value, bool) or value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def as_int(value: Any, default: int = 0) -> int:
    """按整数解析版本与计数，不把布尔值当作 0 或 1。"""
    if isinstance(value, bool) or value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def parse_iso(value: Any, default: float = 0.0) -> float:
    """兼容秒级时间戳和 ISO 时间，缺少时区时按 UTC 解释。"""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if not isinstance(value, str) or not value.strip():
        return default
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return default
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def task_deadline_passed(task: dict[str, Any], now: float) -> bool:
    """统一判断 WATCH 是否已越过 timeoutSeconds，供扫描和原子领取共用。"""
    timeout_value = task.get("timeoutSeconds")
    if timeout_value is None:
        contract = task.get("contract") if isinstance(task.get("contract"), dict) else {}
        timeout_value = contract.get("timeoutSeconds")
    timeout = number(timeout_value, 0.0)
    if timeout <= 0:
        return False
    created = parse_iso(task.get("createdAt"), default=0.0)
    return created > 0 and now >= created + timeout


def is_terminal_task(task: dict[str, Any]) -> bool:
    """兼容只记录状态或通知时间、尚无终态锁字段的旧 WATCH。"""
    return bool(
        task.get("terminalLockedAt")
        or task.get("terminalState")
        or task.get("terminalNotifiedAt")
        or str(task.get("state") or "").upper() in TERMINAL_STATES
    )


def watch_paused(task: dict[str, Any]) -> bool:
    """暂停不是终态，即使已过截止时间也不能自动领取。"""
    return "NEEDS_HUMAN" in (task.get("schedulerState"), task.get("state"))


def owns_lease(
    task: dict[str, Any], owner: str | None, now: float, epoch: int | None = None
) -> bool:
    """同名进程重启也可能接管；显式传入代次时必须与本次领取完全一致。"""
    return bool(
        owner
        and task.get("leaseOwner") == owner
        and number(task.get("leaseUntil")) > now
        and (epoch is None or as_int(task.get("leaseEpoch")) == epoch)
    )


def wakeup_key(user_id: str, conversation_id: str, task: dict[str, Any], version: Any) -> str:
    """全库唯一索引要求键包含会话和父任务；结构化编码避免分隔符歧义。"""
    identity = task.get("taskKey") or task.get("taskId") or task["id"]
    scope = sha256_hex([user_id, conversation_id, task["id"], identity])
    return f"{scope}-WAKEUP-{version if version is not None else 0}"


def contract_hash(contract: dict[str, Any]) -> str:
    """初次生成、策略变更和校验均排除合同自身的摘要。"""
    return sha256_hex({key: value for key, value in contract.items() if key != "contractHash"})
