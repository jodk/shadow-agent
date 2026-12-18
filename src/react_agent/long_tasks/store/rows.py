"""任务行的编解码、版本比较和 SQL。连接及事务由调用方持有。"""
from __future__ import annotations

import json
import sqlite3
import time
from typing import Any

from ..task_rules import as_int, number, parse_iso


def version_less(candidate: Any, current: Any) -> bool:
    """优先比较数值版本；旧的非数字版本仍按字符串顺序判断。"""
    if candidate is None:
        return False
    try:
        return float(candidate) < float(current)
    except (TypeError, ValueError):
        return str(candidate) < str(current) if current is not None else False


def row_to_task(row: sqlite3.Row) -> dict[str, Any]:
    """解码任务，归属与类型以数据库列为准。"""
    try:
        task = json.loads(row["data_json"])
    except (TypeError, ValueError):
        task = {}
    if not isinstance(task, dict):
        task = {}
    task["userId"] = row["user_id"]
    task["conversationId"] = row["conversation_id"]
    task["kind"] = str(row["kind"] or task.get("kind") or "WATCH")
    return task


def _task_for_storage(task: dict[str, Any]) -> dict[str, Any]:
    stored = dict(task)
    # 用户与会话只取复合主键，避免 JSON 副本与实际归属不一致。
    stored.pop("userId", None)
    stored.pop("conversationId", None)
    return stored


def append_event(
    conn: sqlite3.Connection,
    user_id: str,
    conversation_id: str,
    task_id: str,
    event_type: str,
    payload: Any,
    now: float,
) -> None:
    """在当前事务内尽力记录审计事件。"""
    try:
        conn.execute(
            """
            INSERT INTO task_events(user_id, conversation_id, task_id, event_type, payload, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                user_id,
                conversation_id,
                task_id,
                event_type,
                json.dumps(payload, ensure_ascii=False, default=str),
                now,
            ),
        )
    except Exception:
        # 审计失败不阻断主状态迁移。
        return


def write_task(
    conn: sqlite3.Connection,
    user_id: str,
    conversation_id: str,
    task: dict[str, Any],
    *,
    now: float | None = None,
) -> None:
    """递增管理版本并同时写入索引列和任务快照。"""
    task_id = str(task.get("id") or "").strip()
    if not task_id:
        raise ValueError("async task id is required")
    # 管理端 CAS 使用本地版本，不改动连接器的增量查询游标 stateVersion。
    task["adminVersion"] = as_int(task.get("adminVersion")) + 1
    stored = _task_for_storage(task)
    kind = str(stored.get("kind") or "WATCH")
    next_check = stored.get("nextCheckAt")
    next_check_at = None if next_check is None else number(next_check, 0.0)
    created_at = parse_iso(stored.get("createdAt"), default=time.time())
    updated_at = (
        float(now)
        if now is not None
        else parse_iso(stored.get("updatedAt"), default=time.time())
    )
    conn.execute(
        """
        INSERT INTO tasks(
            user_id, conversation_id, id, kind, dedup_key, wakeup_key,
            family, state, terminal_state, terminal_locked_at, wakeup_task_id,
            wakeup_state, lease_owner, lease_until, next_check_at,
            data_json, created_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(user_id, conversation_id, id) DO UPDATE SET
            kind = excluded.kind,
            dedup_key = excluded.dedup_key,
            wakeup_key = excluded.wakeup_key,
            family = excluded.family,
            state = excluded.state,
            terminal_state = excluded.terminal_state,
            terminal_locked_at = excluded.terminal_locked_at,
            wakeup_task_id = excluded.wakeup_task_id,
            wakeup_state = excluded.wakeup_state,
            lease_owner = excluded.lease_owner,
            lease_until = excluded.lease_until,
            next_check_at = excluded.next_check_at,
            data_json = excluded.data_json,
            created_at = excluded.created_at,
            updated_at = excluded.updated_at
        """,
        (
            user_id,
            conversation_id,
            task_id,
            kind,
            stored.get("dedupKey"),
            stored.get("wakeupKey"),
            stored.get("family"),
            stored.get("state"),
            stored.get("terminalState"),
            stored.get("terminalLockedAt"),
            stored.get("wakeupTaskId"),
            stored.get("wakeupState"),
            stored.get("leaseOwner"),
            number(stored.get("leaseUntil"), 0.0),
            next_check_at,
            json.dumps(stored, ensure_ascii=False, default=str),
            created_at,
            updated_at,
        ),
    )


def fetch(
    conn: sqlite3.Connection, user_id: str, conversation_id: str, task_id: str
) -> dict[str, Any] | None:
    """按完整复合主键读取一条任务。"""
    row = conn.execute(
        """
        SELECT * FROM tasks
        WHERE user_id = ? AND conversation_id = ? AND id = ?
        """,
        (user_id, conversation_id, task_id),
    ).fetchone()
    return row_to_task(row) if row is not None else None


def fetch_wakeup_by_key(
    conn: sqlite3.Connection, parent: dict[str, Any]
) -> dict[str, Any] | None:
    """查找同一用户、会话及父任务的通知。"""
    # 旧库曾使用无会话前缀的键。即便父行保留了错误引用，也不跨会话返回结果。
    wakeup_key = parent.get("wakeupKey")
    if not wakeup_key:
        return None
    row = conn.execute(
        """
        SELECT * FROM tasks
        WHERE kind = 'WAKEUP' AND wakeup_key = ? AND user_id = ? AND conversation_id = ?
        LIMIT 1
        """,
        (wakeup_key, parent["userId"], parent["conversationId"]),
    ).fetchone()
    wakeup = row_to_task(row) if row is not None else None
    return wakeup if wakeup and wakeup.get("watchTaskId") == parent["id"] else None
