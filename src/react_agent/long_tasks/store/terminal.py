"""在同一事务中锁定 WATCH、释放执行权并派生唯一 WAKEUP。"""
from __future__ import annotations

import sqlite3
import time
from typing import Any

from ..payload import sha256_hex
from ..task_rules import as_int, is_terminal_task, iso, number, owns_lease, wakeup_key
from . import rows


def lock_and_derive(
    conn: sqlite3.Connection,
    user_id: str,
    conversation_id: str,
    task_id: str,
    *,
    owner: str,
    terminal_state: str,
    state_version: Any,
    evidence: dict[str, Any],
    proof_chain: dict[str, Any],
    result: Any,
    wakeup_delay_seconds: float,
    max_retries: int,
    ack_timeout_seconds: float,
    now: float | None,
    expected_task: dict[str, Any] | None,
    cancel_requested: bool,
) -> dict[str, Any]:
    """原子锁定终态并派生唯一 WAKEUP；拒绝时绝不回写调用方快照。"""
    now_ts = time.time() if now is None else float(now)
    now_iso = iso(now_ts)
    task = rows.fetch(conn, user_id, conversation_id, task_id)
    if not task or task["kind"] != "WATCH":
        return {"locked": False, "duplicate": False, "reason": "task_not_found"}

    # 调度路径携带领取时的代次及令牌；即便新实例已释放租约也不能再提交。
    # 显式取消可以终止空闲或过期任务，但不能抢占异主活租约。
    lease_owner = task.get("leaseOwner")
    lease_until = number(task.get("leaseUntil"))
    if expected_task is not None and (
        as_int(task.get("leaseEpoch")) != as_int(expected_task.get("leaseEpoch"))
        or task.get("executionToken") != expected_task.get("executionToken")
        or lease_owner != expected_task.get("leaseOwner")
        or (cancel_requested and task.get("adminVersion") != expected_task.get("adminVersion"))
    ):
        return {"locked": False, "duplicate": False, "reason": "lease_conflict"}

    if is_terminal_task(task):
        existing_wakeup = rows.fetch_wakeup_by_key(conn, task)
        events = task.get("lateEvents")
        if not isinstance(events, list):
            events = []
        events.append(
            {
                "at": now_iso,
                "type": "duplicate_terminal",
                "state": str(terminal_state or "").upper(),
                "stateVersion": state_version,
                "owner": owner,
                "wakeupKey": task.get("wakeupKey"),
            }
        )
        task["lateEvents"] = events[-50:]
        rows.write_task(conn, user_id, conversation_id, task, now=now_ts)
        rows.append_event(
            conn,
            user_id,
            conversation_id,
            task_id,
            "duplicate_terminal",
            {"state": terminal_state, "stateVersion": state_version, "owner": owner},
            now_ts,
        )
        return {
            "locked": False,
            "duplicate": True,
            "reason": "terminal_already_locked",
            "wakeup": dict(existing_wakeup) if existing_wakeup else None,
            "wakeupTaskId": (
                existing_wakeup.get("id") if existing_wakeup else task.get("wakeupTaskId")
            ),
            "wakeupKey": task.get("wakeupKey"),
        }

    # 兼容旧调用直接锁定从未被领取的任务。已有领取历史的调度写必须持租。
    unclaimed = not lease_owner and not task.get("leaseEpoch") and expected_task is None
    can_cancel = (
        cancel_requested
        and terminal_state in {"CANCELED", "CANCELLED"}
        and (not lease_owner or lease_until <= now_ts)
    )
    if not (unclaimed or can_cancel or owns_lease(task, owner, now_ts)):
        return {
            "locked": False,
            "duplicate": False,
            "reason": "lease_conflict",
            "leaseOwner": lease_owner,
            "leaseUntil": lease_until,
        }

    current_version = task.get("stateVersion")
    if rows.version_less(state_version, current_version):
        events = task.get("lateEvents")
        if not isinstance(events, list):
            events = []
        events.append(
            {
                "at": now_iso,
                "type": "stale_terminal_version",
                "state": str(terminal_state or "").upper(),
                "stateVersion": state_version,
                "currentStateVersion": current_version,
                "owner": owner,
            }
        )
        task["lateEvents"] = events[-50:]
        rows.write_task(conn, user_id, conversation_id, task, now=now_ts)
        rows.append_event(
            conn,
            user_id,
            conversation_id,
            task_id,
            "stale_terminal_version",
            {
                "state": terminal_state,
                "stateVersion": state_version,
                "currentStateVersion": current_version,
            },
            now_ts,
        )
        return {
            "locked": False,
            "duplicate": False,
            "reason": "stale_version",
            "stateVersion": state_version,
            "currentStateVersion": current_version,
        }

    normalized_terminal = str(terminal_state or "").upper()
    if state_version is None:
        state_version = current_version
    key = wakeup_key(user_id, conversation_id, task, state_version)

    if cancel_requested and expected_task and "admin" in expected_task:
        # 本地停止、远端操作占位和审计与终态锁同时提交。
        task["admin"] = expected_task["admin"]
    task.update(
        {
            "terminalLockedAt": now_iso,
            "terminalLockedBy": owner,
            "terminalState": normalized_terminal,
            "state": normalized_terminal,
            "lastNormalizedState": normalized_terminal,
            "schedulerState": "DONE",
            "stateVersion": (
                state_version if state_version is not None else current_version
            ),
            "evidence": dict(evidence or {}),
            "proofChain": proof_chain,
            "lastResult": result,
            "lastCheckedAt": now_iso,
            "nextCheckAt": None,
            "wakeupKey": key,
            "leaseOwner": None,
            "leaseUntil": 0,
            "updatedAt": now_iso,
        }
    )
    token = dict(task.get("executionToken") or {})
    token_version = as_int(token.get("version"), 0) + 1
    task["executionToken"] = {
        **token,
        "state": "RELEASED",
        "version": token_version,
        "holder": None,
        "leaseUntil": 0,
        "updatedAt": now_iso,
    }

    wakeup = rows.fetch_wakeup_by_key(conn, task)
    if wakeup is None:
        wakeup_id = f"wake-{sha256_hex(key)[:24]}"
        wakeup = {
            "id": wakeup_id,
            "kind": "WAKEUP",
            "wakeupKey": key,
            "watchTaskId": task_id,
            "family": task.get("family") or "",
            "taskKey": task.get("taskKey") or "",
            "handle": task.get("handle") or "",
            "taskId": task.get("taskId") or task.get("taskKey") or task.get("handle") or "",
            "monitorTool": task.get("watchTool") or task.get("monitorTool") or "",
            "watchTool": task.get("watchTool") or task.get("monitorTool") or "",
            "state": "PENDING",
            "schedulerState": "PENDING",
            "stateVersion": state_version,
            "terminalState": normalized_terminal,
            "evidence": dict(evidence or {}),
            "proofChain": proof_chain,
            "result": result,
            "firstDelaySeconds": float(wakeup_delay_seconds),
            "backoff": "exponential",
            "backoffBase": 2.0,
            "retryCount": 0,
            "maxRetries": int(max_retries),
            "ackTimeoutSeconds": float(ack_timeout_seconds),
            "nextCheckAt": now_ts + float(wakeup_delay_seconds),
            "createdAt": now_iso,
            "updatedAt": now_iso,
            "wakeupAckedAt": None,
            "wakeupLastError": None,
            "leaseOwner": None,
            "leaseUntil": 0,
            "dispatchStartedAt": None,
        }
        rows.write_task(conn, user_id, conversation_id, wakeup, now=now_ts)

    task["wakeupTaskId"] = wakeup.get("id")
    task["wakeupState"] = wakeup.get("state") or "PENDING"
    task["wakeupDerivedAt"] = task.get("wakeupDerivedAt") or now_iso
    rows.write_task(conn, user_id, conversation_id, task, now=now_ts)
    rows.append_event(
        conn,
        user_id,
        conversation_id,
        task_id,
        "terminal_locked",
        {
            "state": normalized_terminal,
            "stateVersion": state_version,
            "wakeupKey": key,
            "wakeupTaskId": wakeup.get("id"),
        },
        now_ts,
    )
    return {
        "locked": True,
        "duplicate": False,
        "task": {**task, "userId": user_id, "conversationId": conversation_id},
        "wakeup": {**wakeup, "userId": user_id, "conversationId": conversation_id},
        "wakeupTaskId": wakeup.get("id"),
        "wakeupKey": key,
    }
