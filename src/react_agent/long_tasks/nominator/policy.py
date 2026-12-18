"""解析 WATCH 和 WAKEUP 的调度策略、超时与环境覆盖。"""
from __future__ import annotations

import os
from typing import Any

from ..task_rules import number
from .declaration import field_value

_INTERVAL_KEYS = (
    "pollIntervalSeconds",
    "poll_interval_seconds",
    "schedulePeriod",
    "schedule_period",
    "intervalSeconds",
    "interval_seconds",
)
_TIMEOUT_KEYS = (
    "timeoutSeconds",
    "timeout_seconds",
    "maxDurationSeconds",
    "max_duration_seconds",
    "timeout",
)

DEFAULT_WATCH_FIRST_DELAY_SECONDS = 10.0
DEFAULT_WAKEUP_FIRST_DELAY_SECONDS = 5.0
DEFAULT_ACK_TIMEOUT_SECONDS = 60.0
DEFAULT_MAX_RETRIES = 10
DEFAULT_TIMEOUT_SECONDS = 24 * 3600.0


def _schema_default(policy_schema: Any, field: str, default: Any) -> Any:
    if isinstance(policy_schema, dict):
        entry = policy_schema.get(field)
        if isinstance(entry, dict) and "default" in entry:
            return entry.get("default")
        if entry is not None and not isinstance(entry, dict):
            return entry
    return default


def _positive_float(value: Any, default: float) -> float:
    parsed = number(value, default)
    return parsed if parsed > 0 else default


def resolve_timeout(declaration: dict[str, Any], result: Any) -> float:
    """超时优先取声明或旧响应的正数秒值，否则使用内置时限。"""
    return _positive_float(field_value(declaration, result, _TIMEOUT_KEYS), DEFAULT_TIMEOUT_SECONDS)


def resolve_policy(
    declaration: dict[str, Any] | None,
    result: Any | None,
    *,
    legacy: bool = False,
) -> dict[str, Any]:
    """固化首轮延时、后续间隔、重试和 ACK 策略，旧任务仍允许立即首查。"""
    declaration = declaration or {}
    policy_schema = declaration.get("policySchema")
    if not isinstance(policy_schema, dict):
        policy_schema = declaration.get("policy_schema") if isinstance(declaration.get("policy_schema"), dict) else {}

    raw_interval = field_value(declaration, result, _INTERVAL_KEYS)
    legacy_interval = _positive_float(raw_interval, DEFAULT_WATCH_FIRST_DELAY_SECONDS)
    if legacy:
        first_delay = 0.0
        poll_interval = legacy_interval
    else:
        declared_first_delay = _schema_default(policy_schema, "first_delay", declaration.get("first_delay"))
        first_delay = (
            _positive_float(declared_first_delay, DEFAULT_WATCH_FIRST_DELAY_SECONDS)
            if declared_first_delay is not None
            else legacy_interval
        )
        poll_interval = _positive_float(raw_interval, first_delay)

    backoff = _schema_default(policy_schema, "backoff", declaration.get("backoff", "exponential"))
    if isinstance(backoff, dict):
        backoff = backoff.get("default") or "exponential"
    backoff = str(backoff or "exponential").strip().lower()
    if backoff not in {"fixed", "exponential", "ladder"}:
        backoff = "exponential"

    max_retries = int(
        _positive_float(
            _schema_default(policy_schema, "max_retries", declaration.get("max_retries")),
            float(DEFAULT_MAX_RETRIES),
        )
    )
    ack_timeout = _positive_float(
        _schema_default(policy_schema, "ack_timeout_seconds", declaration.get("ack_timeout_seconds")),
        DEFAULT_ACK_TIMEOUT_SECONDS,
    )
    wakeup_first_delay = _positive_float(
        _schema_default(
            policy_schema,
            "wakeup_first_delay_seconds",
            declaration.get("wakeup_first_delay_seconds"),
        ),
        DEFAULT_WAKEUP_FIRST_DELAY_SECONDS,
    )
    wakeup_first_delay = _positive_float(
        settings_env("ASYNC_TASK_WAKEUP_FIRST_DELAY_SECONDS"),
        wakeup_first_delay,
    )

    return {
        "first_delay": first_delay,
        "backoff": backoff,
        "poll_interval_seconds": poll_interval,
        "max_retries": max_retries if max_retries > 0 else DEFAULT_MAX_RETRIES,
        "ack_timeout_seconds": ack_timeout,
        "wakeup_first_delay_seconds": wakeup_first_delay,
        "declared": bool(policy_schema) or any(
            declaration.get(key) is not None
            for key in ("first_delay", "backoff", "max_retries", "wakeup_first_delay_seconds")
        ),
        "schema": dict(policy_schema),
    }


def settings_env(name: str) -> str | None:
    """读取可选调度策略覆盖值，空字符串不覆盖合同默认值。"""
    return os.getenv(name, "").strip() or None
