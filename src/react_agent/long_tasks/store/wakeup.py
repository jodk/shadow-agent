"""WAKEUP 投递状态迁移；每次变更与父任务同步共用调用方事务。"""
from __future__ import annotations

import sqlite3
import time
from typing import Any

from ..task_rules import as_int, iso, number, owns_lease
from . import rows


def _sync_parent_wakeup_state(
    conn: sqlite3.Connection,
    wakeup: dict[str, Any],
    state: str,
    *,
    error: Any = None,
    notified_at: str | None = None,
    failed_at: str | None = None,
) -> None:
    watch_task_id = str(wakeup.get("watchTaskId") or "")
    if not watch_task_id:
        return
    user_id = str(wakeup.get("userId") or "")
    conversation_id = str(wakeup.get("conversationId") or "")
    parent = rows.fetch(conn, user_id, conversation_id, watch_task_id)
    if parent is None or parent.get("wakeupTaskId") not in (None, "", wakeup["id"]):
        return
    parent["wakeupState"] = state
    parent["wakeupRetryCount"] = wakeup.get("retryCount", 0)
    parent["wakeupTaskId"] = wakeup.get("id") or parent.get("wakeupTaskId")
    parent["wakeupKey"] = wakeup.get("wakeupKey") or parent.get("wakeupKey")
    if error is not None:
        parent["wakeupLastError"] = error
    if notified_at:
        parent["terminalNotifiedAt"] = notified_at
    if failed_at:
        failures = parent.get("wakeupFailures")
        if not isinstance(failures, list):
            failures = []
        failures.append(
            {
                "at": failed_at,
                "wakeupTaskId": wakeup.get("id"),
                "error": error,
            }
        )
        parent["wakeupFailures"] = failures[-20:]
    parent["updatedAt"] = wakeup.get("updatedAt") or parent.get("updatedAt")
    rows.write_task(conn, user_id, conversation_id, parent)


def claim(
    conn: sqlite3.Connection,
    user_id: str,
    conversation_id: str,
    wakeup_id: str,
    owner: str,
    lease_seconds: float,
    *,
    now: float | None,
) -> dict[str, Any] | None:
    """领取到期的待投递通知并同步父任务。"""
    now_ts = time.time() if now is None else float(now)
    wakeup = rows.fetch(conn, user_id, conversation_id, wakeup_id)
    if not isinstance(wakeup, dict) or str(wakeup.get("kind") or "") != "WAKEUP":
        return None
    if str(wakeup.get("state") or "").upper() != "PENDING":
        return None
    next_check = number(wakeup.get("nextCheckAt"))
    if (
        next_check > now_ts
        or not owner
        or (wakeup.get("leaseOwner") and number(wakeup.get("leaseUntil")) > now_ts)
    ):
        return None
    wakeup.update(
        {
            "state": "DISPATCHING",
            "schedulerState": "DISPATCHING",
            "leaseOwner": owner,
            "leaseEpoch": as_int(wakeup.get("leaseEpoch")) + 1,
            "leaseUntil": now_ts + max(1.0, float(lease_seconds)),
            "dispatchStartedAt": now_ts,
            "updatedAt": iso(now_ts),
        }
    )
    rows.write_task(conn, user_id, conversation_id, wakeup, now=now_ts)
    _sync_parent_wakeup_state(conn, wakeup, "DISPATCHING")
    rows.append_event(
        conn,
        user_id,
        conversation_id,
        wakeup_id,
        "wakeup_claimed",
        {"owner": owner},
        now_ts,
    )
    return {**wakeup, "userId": user_id, "conversationId": conversation_id}


def ack(
    conn: sqlite3.Connection,
    user_id: str,
    conversation_id: str,
    wakeup_id: str,
    owner: str | None,
    *,
    now: float | None,
    expected_epoch: int | None,
) -> bool:
    """只有当前派发能 ACK；保留宿主省略 owner 的旧接口。"""
    now_ts = time.time() if now is None else float(now)
    wakeup = rows.fetch(conn, user_id, conversation_id, wakeup_id)
    if not isinstance(wakeup, dict) or str(wakeup.get("kind") or "") != "WAKEUP":
        return False
    if str(wakeup.get("state") or "").upper() != "DISPATCHING":
        return False
    if not owns_lease(wakeup, owner or wakeup.get("leaseOwner"), now_ts, expected_epoch):
        return False
    wakeup.update(
        {
            "state": "ACKED",
            "schedulerState": "ACKED",
            "wakeupAckedAt": iso(now_ts),
            "updatedAt": iso(now_ts),
        }
    )
    rows.write_task(conn, user_id, conversation_id, wakeup, now=now_ts)
    _sync_parent_wakeup_state(conn, wakeup, "ACKED")
    rows.append_event(
        conn, user_id, conversation_id, wakeup_id, "wakeup_acked", {}, now_ts
    )
    return True


def complete(
    conn: sqlite3.Connection,
    user_id: str,
    conversation_id: str,
    wakeup_id: str,
    owner: str | None,
    *,
    now_ts: float,
    now_iso: str,
) -> bool:
    """ACK 是持久化投递凭证；恢复者可不带 owner，仅补齐 DONE 和父任务。"""
    wakeup = rows.fetch(conn, user_id, conversation_id, wakeup_id)
    if not isinstance(wakeup, dict) or str(wakeup.get("kind") or "") != "WAKEUP":
        return False
    if str(wakeup.get("state") or "").upper() != "ACKED":
        return False
    current_owner = str(wakeup.get("leaseOwner") or "")
    if owner and current_owner and current_owner != owner:
        return False
    wakeup.update(
        {
            "state": "DONE",
            "schedulerState": "DONE",
            "completedAt": now_iso,
            "updatedAt": now_iso,
            "leaseOwner": None,
            "leaseUntil": 0,
        }
    )
    rows.write_task(conn, user_id, conversation_id, wakeup, now=now_ts)
    _sync_parent_wakeup_state(conn, wakeup, "DONE", notified_at=now_iso)
    rows.append_event(conn, user_id, conversation_id, wakeup_id, "wakeup_done", {}, now_ts)
    return True


def fail(
    conn: sqlite3.Connection,
    user_id: str,
    conversation_id: str,
    wakeup_id: str,
    owner: str | None,
    error: Any,
    *,
    now: float | None,
    max_retries: int | None,
    base_delay: float | None,
    expected_epoch: int | None,
) -> dict[str, Any] | None:
    """仅处理当前派发的失败，超时回收必须在锁内重验期限和派发代次。"""
    now_ts = time.time() if now is None else float(now)
    now_iso = iso(now_ts)
    wakeup = rows.fetch(conn, user_id, conversation_id, wakeup_id)
    if not isinstance(wakeup, dict) or str(wakeup.get("kind") or "") != "WAKEUP":
        return None
    current_state = str(wakeup.get("state") or "").upper()
    if current_state not in {"PENDING", "DISPATCHING"}:
        return {
            "failed": False,
            "state": current_state,
            "reason": "wakeup_already_finished",
        }
    if owner:
        if current_state != "DISPATCHING" or not owns_lease(
            wakeup, owner, now_ts, expected_epoch
        ):
            return None
    elif current_state == "DISPATCHING":
        deadline = number(wakeup.get("dispatchStartedAt")) + number(
            wakeup.get("ackTimeoutSeconds"), 60.0
        )
        if max(deadline, number(wakeup.get("leaseUntil"))) > now_ts:
            return None
        if expected_epoch is not None and expected_epoch != as_int(wakeup.get("leaseEpoch")):
            return None
    elif expected_epoch is not None or number(wakeup.get("nextCheckAt")) > now_ts:
        # 旧接口允许对到期 PENDING 手工记失败；过期扫描不能重复计次。
        return None

    retry_count = as_int(wakeup.get("retryCount"), 0) + 1
    retry_limit = (
        int(max_retries) if max_retries is not None else as_int(wakeup.get("maxRetries"), 10)
    )
    error_value = error if isinstance(error, (dict, list, str)) else str(error)
    wakeup.update(
        {
            "retryCount": retry_count,
            "wakeupLastError": error_value,
            "updatedAt": now_iso,
            "leaseOwner": None,
            "leaseUntil": 0,
            "dispatchStartedAt": None,
        }
    )
    if retry_count > retry_limit:
        wakeup.update(
            {
                "state": "FAILED",
                "schedulerState": "FAILED",
                "failedAt": now_iso,
            }
        )
        rows.write_task(conn, user_id, conversation_id, wakeup, now=now_ts)
        _sync_parent_wakeup_state(
            conn,
            wakeup,
            "FAILED",
            error=error_value,
            failed_at=now_iso,
        )
        return {
            "failed": True,
            "exhausted": True,
            "state": "FAILED",
            "retryCount": retry_count,
            "maxRetries": retry_limit,
            "error": error_value,
        }

    delay_base = (
        float(base_delay)
        if base_delay is not None
        else number(
            wakeup.get("firstDelaySeconds"),
            number(wakeup.get("baseDelaySeconds"), 5.0),
        )
    )
    delay_base = delay_base if delay_base > 0 else 5.0
    delay = min(3600.0, delay_base * (2.0 ** (retry_count - 1)))
    wakeup.update(
        {
            "state": "PENDING",
            "schedulerState": "PENDING",
            "nextCheckAt": now_ts + delay,
        }
    )
    rows.write_task(conn, user_id, conversation_id, wakeup, now=now_ts)
    _sync_parent_wakeup_state(conn, wakeup, "PENDING", error=error_value)
    rows.append_event(
        conn,
        user_id,
        conversation_id,
        wakeup_id,
        "wakeup_failed",
        {"retryCount": retry_count, "delaySeconds": delay, "error": error_value},
        now_ts,
    )
    return {
        "failed": True,
        "exhausted": False,
        "state": "PENDING",
        "retryCount": retry_count,
        "maxRetries": retry_limit,
        "nextCheckAt": wakeup["nextCheckAt"],
        "delaySeconds": delay,
        "error": error_value,
    }
