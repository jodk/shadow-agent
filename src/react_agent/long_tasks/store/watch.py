"""WATCH 的领取、轮询提交、令牌交接与迟到事件。"""
from __future__ import annotations

import sqlite3
import time
from typing import Any

from ..task_rules import (
    as_int,
    is_terminal_task,
    iso,
    number,
    owns_lease,
    task_deadline_passed,
    watch_paused,
)
from . import rows

_EXECUTION_TOKEN_TRANSITIONS: dict[str, set[str]] = {
    "IDLE": {"HELD_LLM", "HANDOFF"},
    "HELD_LLM": {"HANDOFF", "RELEASED"},
    "HANDOFF": {"HELD_SCHED", "RELEASED"},
    "HELD_SCHED": {"HELD_SCHED", "HANDOFF", "RELEASED"},
    "RELEASED": set(),
}


def claim(
    conn: sqlite3.Connection,
    user_id: str,
    conversation_id: str,
    task_id: str,
    owner: str,
    lease_seconds: float,
    *,
    due_only: bool,
) -> dict[str, Any] | None:
    """领取 WATCH；扫描结果可能已过时，调度器必须在锁内再次判断到期时间。"""
    task = rows.fetch(conn, user_id, conversation_id, task_id)
    if not isinstance(task, dict):
        return None
    if str(task.get("kind") or "WATCH") != "WATCH":
        return None
    if not owner or is_terminal_task(task) or watch_paused(task):
        return None
    now = time.time()
    if due_only and (
        number(task.get("nextCheckAt")) > now
        and not task_deadline_passed(task, now)
    ):
        return None
    if task.get("leaseOwner") and number(task.get("leaseUntil")) > now:
        return None
    # 旧版本分两次计时，调度令牌可能晚于任务租约到期。只回收已过期
    # 租约对应的令牌，不能借领取任务抢走独立持有者的执行权。
    token = task.get("executionToken")
    if (
        task.get("leaseOwner")
        and isinstance(token, dict)
        and token.get("state") == "HELD_SCHED"
        and token.get("holder") == task["leaseOwner"]
        and number(token.get("leaseUntil")) > now
    ):
        token["leaseUntil"] = 0
    task.update(
        {
            "leaseOwner": owner,
            "leaseEpoch": as_int(task.get("leaseEpoch")) + 1,
            "leaseUntil": now + max(1.0, float(lease_seconds)),
            "state": "RUNNING",
            "schedulerState": "DISPATCHING",
            "dispatchStartedAt": now,
            "updatedAt": iso(now),
        }
    )
    rows.write_task(conn, user_id, conversation_id, task, now=now)
    rows.append_event(
        conn,
        user_id,
        conversation_id,
        task_id,
        "watch_claimed",
        {"owner": owner, "leaseUntil": task["leaseUntil"]},
        now,
    )
    return {**task, "userId": user_id, "conversationId": conversation_id}


def complete(
    conn: sqlite3.Connection,
    user_id: str,
    conversation_id: str,
    task_id: str,
    task: dict[str, Any],
    owner: str,
    *,
    late_event: dict[str, Any] | None,
) -> bool:
    """按领取代次提交一次轮询。失败、证据不足和 finally 释放也走相同条件。"""
    current = rows.fetch(conn, user_id, conversation_id, task_id)
    now = time.time()
    if not current or current["kind"] != "WATCH" or is_terminal_task(current):
        return False
    if (
        task.get("id") != task_id
        or task.get("kind", "WATCH") != "WATCH"
        or not owns_lease(current, owner, now, as_int(task.get("leaseEpoch")))
        or current.get("executionToken") != task.get("executionToken")
        or rows.version_less(task.get("stateVersion"), current.get("stateVersion"))
    ):
        return False
    updated = {**task, "leaseOwner": None, "leaseUntil": 0}
    # 轮询结束即交还执行权，避免下一轮已到期却仍被上一轮令牌占用。
    token = current.get("executionToken")
    if isinstance(token, dict) and token.get("holder") == owner:
        updated["executionToken"] = {**token, "leaseUntil": 0}
    if current.get("lateEvents"):
        updated["lateEvents"] = current["lateEvents"]
    if late_event:
        updated["lateEvents"] = [*(current.get("lateEvents") or []), late_event][-50:]
        rows.append_event(
            conn, user_id, conversation_id, task_id, late_event["type"], late_event, now
        )
    rows.write_task(conn, user_id, conversation_id, updated)
    return True


def transition_execution_token(
    conn: sqlite3.Connection,
    user_id: str,
    conversation_id: str,
    task_id: str,
    *,
    expected_version: int,
    desired: str,
    owner: str | None,
    lease_seconds: float | None,
    reason: str | None,
    now: float | None,
    expected_epoch: int | None,
) -> dict[str, Any] | None:
    """校验令牌版本和持有权后交接执行权。"""
    now_ts = time.time() if now is None else float(now)
    now_iso = iso(now_ts)
    task = rows.fetch(conn, user_id, conversation_id, task_id)
    if not task or task["kind"] != "WATCH" or is_terminal_task(task):
        return None
    if (
        expected_epoch is not None or task.get("leaseOwner") or task.get("leaseEpoch")
    ) and not owns_lease(task, owner, now_ts, expected_epoch):
        return None
    raw_token = task.get("executionToken")
    token = (
        dict(raw_token)
        if isinstance(raw_token, dict)
        else {
            "state": "IDLE",
            "version": 0,
            "holder": None,
            "leaseUntil": 0,
        }
    )
    current_state = str(token.get("state") or "IDLE").upper()
    current_version = as_int(token.get("version"), 0)
    if int(expected_version) != current_version:
        return None
    if desired not in _EXECUTION_TOKEN_TRANSITIONS.get(current_state, set()):
        return None

    current_holder = str(token.get("holder") or "")
    current_lease_until = number(token.get("leaseUntil"))
    if (
        current_state == "HELD_SCHED"
        and current_holder
        and current_holder != owner
        and current_lease_until > now_ts
    ):
        return None

    if desired == "HELD_LLM":
        holder = "llm"
        lease_until = 0.0
    elif desired == "HELD_SCHED":
        holder = owner or current_holder or "scheduler"
        lease_until = now_ts + max(1.0, float(lease_seconds or 90.0))
        if task.get("leaseOwner"):
            # 两把锁必须一起过期，否则接管者拿到任务却无法接管执行令牌。
            lease_until = min(lease_until, number(task.get("leaseUntil")))
    elif desired == "HANDOFF":
        holder = owner or "handoff"
        lease_until = 0.0
    elif desired == "RELEASED":
        holder = None
        lease_until = 0.0
    else:
        holder = owner or current_holder
        lease_until = 0.0

    updated = {
        **token,
        "state": desired,
        "version": current_version + 1,
        "holder": holder,
        "leaseUntil": lease_until,
        "updatedAt": now_iso,
    }
    if reason:
        updated["lastReason"] = str(reason)
    task["executionToken"] = updated
    history = task.get("executionTokenHistory")
    if not isinstance(history, list):
        history = []
    history.append(
        {
            "at": now_iso,
            "from": current_state,
            "to": desired,
            "fromVersion": current_version,
            "toVersion": updated["version"],
            "owner": owner,
            "reason": reason,
        }
    )
    task["executionTokenHistory"] = history[-50:]
    task["updatedAt"] = now_iso
    rows.write_task(conn, user_id, conversation_id, task, now=now_ts)
    rows.append_event(
        conn,
        user_id,
        conversation_id,
        task_id,
        "execution_token_transition",
        {
            "from": current_state,
            "to": desired,
            "version": updated["version"],
            "owner": owner,
            "reason": reason,
        },
        now_ts,
    )
    return dict(updated)


def record_late_event(
    conn: sqlite3.Connection,
    user_id: str,
    conversation_id: str,
    task_id: str,
    event: dict[str, Any],
) -> bool:
    """在最新记录上追加迟到事件，不覆盖当前任务状态。"""
    task = rows.fetch(conn, user_id, conversation_id, task_id)
    if not isinstance(task, dict):
        return False
    events = task.get("lateEvents")
    if not isinstance(events, list):
        events = []
    events.append(dict(event))
    task["lateEvents"] = events[-50:]
    task["updatedAt"] = iso()
    rows.write_task(conn, user_id, conversation_id, task)
    rows.append_event(
        conn,
        user_id,
        conversation_id,
        task_id,
        str(event.get("type") or "late_event"),
        event,
        time.time(),
    )
    return True
