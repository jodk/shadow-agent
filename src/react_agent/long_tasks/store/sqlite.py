"""WATCH 与 WAKEUP 的 SQLite 持久化边界。

进程内锁只保护连接；跨进程靠 BEGIN IMMEDIATE 在读取条件前取得写锁。
查重与登记、租约校验与写回、终态锁与派生通知分别在同一事务内完成。
外部版本 stateVersion 不能区分同一版本的两次轮询，因此每次领取还会
递增 JSON 中的 leaseEpoch。旧记录按第 0 代读取，无需迁移或重写旧键。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from ..task_rules import as_int, is_terminal_task, iso, number, watch_paused
from . import rows, terminal, wakeup, watch
from .base import AsyncTaskStore


class SQLiteTaskStore(AsyncTaskStore):
    """用同一 SQLite 事务保护 WATCH 终态、通知资格和 WAKEUP 记录。"""

    def __init__(self, path: str | Path = "./data/long_tasks.db") -> None:
        self.path = str(path)
        if self.path not in {":memory:", ""}:
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            self.path,
            timeout=30.0,
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout = 5000")
        if self.path not in {":memory:", ""}:
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute("PRAGMA synchronous = NORMAL")
        self._initialize()

    def close(self) -> None:
        """关闭当前连接，允许重复关闭。"""
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                return

    # ------------------------------------------------------------------
    # 连接、表结构与事务
    # ------------------------------------------------------------------

    def _initialize(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    user_id TEXT NOT NULL,
                    conversation_id TEXT NOT NULL,
                    id TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'WATCH',
                    dedup_key TEXT,
                    wakeup_key TEXT,
                    family TEXT,
                    state TEXT,
                    terminal_state TEXT,
                    terminal_locked_at TEXT,
                    wakeup_task_id TEXT,
                    wakeup_state TEXT,
                    lease_owner TEXT,
                    lease_until REAL NOT NULL DEFAULT 0,
                    next_check_at REAL,
                    data_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (user_id, conversation_id, id)
                );

                CREATE INDEX IF NOT EXISTS idx_tasks_dedup
                    ON tasks(user_id, conversation_id, dedup_key);

                CREATE UNIQUE INDEX IF NOT EXISTS idx_tasks_wakeup_key
                    ON tasks(wakeup_key)
                    WHERE kind = 'WAKEUP' AND wakeup_key IS NOT NULL;

                CREATE INDEX IF NOT EXISTS idx_tasks_user_kind
                    ON tasks(user_id, kind);

                CREATE TABLE IF NOT EXISTS families (
                    user_id TEXT NOT NULL,
                    conversation_id TEXT NOT NULL,
                    family TEXT NOT NULL,
                    record_json TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (user_id, conversation_id, family)
                );

                CREATE TABLE IF NOT EXISTS task_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL,
                    conversation_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    created_at REAL NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_task_events_task
                    ON task_events(user_id, conversation_id, task_id);
                """
            )

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        """先获取写锁再检查条件，异常时回滚整个状态迁移。"""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    def register_once(
        self, user_id: str, conversation_id: str, task: dict[str, Any]
    ) -> dict[str, Any]:
        """先取 SQLite 写锁再查重；允许旧库已有重复键，不强建唯一索引。"""
        with self._tx() as conn:
            # find_by_dedup_key 只重入连接锁，不另开事务。无键时仍保护原主键。
            existing = self.find_by_dedup_key(
                user_id, conversation_id, str(task.get("dedupKey") or "")
            ) or rows.fetch(conn, user_id, conversation_id, str(task.get("id") or "").strip())
            if existing is not None:
                return existing
            rows.write_task(conn, user_id, conversation_id, task)
            return task

    def upsert(self, user_id: str, conversation_id: str, task: dict[str, Any]) -> None:
        """写入任务，不用过期快照覆盖已推进的记录。"""
        task_id = str(task.get("id") or "").strip()
        if not task_id:
            raise ValueError("async task id is required")
        stored = dict(task)
        stored.setdefault("kind", "WATCH")
        with self._tx() as conn:
            current = rows.fetch(conn, user_id, conversation_id, task_id)
            if current:
                # 旧接口仍可维护待调度记录，但不允许旧快照复活终态或绕过领取代次。
                if (
                    current["kind"] != stored["kind"]
                    or (
                        current.get("admin")
                        and stored.get("adminVersion") != current.get("adminVersion")
                    )
                    or watch_paused(current)
                    or as_int(current.get("leaseEpoch")) != as_int(stored.get("leaseEpoch"))
                    or current.get("leaseOwner") != stored.get("leaseOwner")
                    or rows.version_less(stored.get("stateVersion"), current.get("stateVersion"))
                ):
                    return
                stored["adminVersion"] = current.get("adminVersion", 0)
                if current.get("leaseOwner") and number(current.get("leaseUntil")) <= time.time():
                    return
                if current["kind"] == "WATCH" and is_terminal_task(current):
                    return
                if current["kind"] == "WAKEUP" and current.get("state") in {
                    "ACKED",
                    "DONE",
                    "FAILED",
                }:
                    return
            rows.write_task(conn, user_id, conversation_id, stored)

    def get(self, user_id: str, conversation_id: str, task_id: str) -> dict[str, Any] | None:
        """按用户、会话和任务 ID 查询。"""
        with self._lock:
            return rows.fetch(self._conn, user_id, conversation_id, task_id)

    @contextmanager
    def edit_watch(
        self,
        user_id: str,
        conversation_id: str,
        task_id: str,
        *,
        version: int | None = None,
        retry_wakeup: bool = False,
    ) -> Iterator[dict[str, Any]]:
        """在同一事务内复核版本、记录审计及重排原通知。事务内禁止外部等待。"""
        with self._tx() as conn:
            task = rows.fetch(conn, user_id, conversation_id, task_id)
            if not task or task["kind"] != "WATCH":
                raise ValueError("任务不存在")
            if version is not None and task.get("adminVersion", 0) != version:
                raise ValueError("任务版本已变化，请刷新")
            yield task
            now = time.time()
            if retry_wakeup:
                wake = rows.fetch_wakeup_by_key(conn, task)
                if (
                    not wake
                    or wake["id"] != task.get("wakeupTaskId")
                    or wake.get("state") != "FAILED"
                    or wake.get("wakeupAckedAt")
                    or task.get("terminalNotifiedAt")
                ):
                    raise ValueError("通知不可重投，请刷新")
                wake.update(
                    state="PENDING",
                    schedulerState="PENDING",
                    retryCount=0,
                    nextCheckAt=now,
                    updatedAt=iso(now),
                    wakeupLastError=None,
                )
                wake.pop("failedAt", None)
                rows.write_task(conn, user_id, conversation_id, wake, now=now)
                task.update(wakeupState="PENDING", wakeupRetryCount=0, wakeupLastError=None)
            task["updatedAt"] = iso(now)
            rows.write_task(conn, user_id, conversation_id, task, now=now)

    def get_any(self, task_id: str) -> dict[str, Any] | None:
        """无用户、会话条件时，按 ID 返回最近更新的一条。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tasks WHERE id = ? ORDER BY updated_at DESC LIMIT 1",
                (str(task_id),),
            ).fetchone()
            return rows.row_to_task(row) if row is not None else None

    def list(self, user_id: str | None = None) -> list[dict[str, Any]]:
        """按创建时间和 ID 列出任务，可按用户筛选。"""
        query = "SELECT * FROM tasks"
        params: tuple[Any, ...] = ()
        if user_id is not None:
            query += " WHERE user_id = ?"
            params = (user_id,)
        query += " ORDER BY created_at ASC, id ASC"
        with self._lock:
            records = self._conn.execute(query, params).fetchall()
            return [rows.row_to_task(row) for row in records]

    def update(self, user_id: str, conversation_id: str, task: dict[str, Any]) -> None:
        """通过与 upsert 相同的条件更新任务。"""
        self.upsert(user_id, conversation_id, task)

    def find_by_dedup_key(
        self, user_id: str, conversation_id: str, dedup_key: str
    ) -> dict[str, Any] | None:
        """返回同一用户和会话中最早登记的匹配任务。"""
        if not dedup_key:
            return None
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM tasks
                WHERE user_id = ? AND conversation_id = ? AND dedup_key = ?
                ORDER BY created_at ASC, id ASC LIMIT 1
                """,
                (user_id, conversation_id, dedup_key),
            ).fetchone()
            return rows.row_to_task(row) if row is not None else None

    def claim(
        self,
        user_id: str,
        conversation_id: str,
        task_id: str,
        owner: str,
        lease_seconds: float,
        *,
        due_only: bool = False,
    ) -> dict[str, Any] | None:
        """领取 WATCH；扫描结果可能已过时，调度器必须在锁内再次判断到期时间。"""
        with self._tx() as conn:
            return watch.claim(
                conn, user_id, conversation_id, task_id, owner, lease_seconds,
                due_only=due_only,
            )

    def complete(
        self,
        user_id: str,
        conversation_id: str,
        task_id: str,
        task: dict[str, Any],
        owner: str,
        *,
        late_event: dict[str, Any] | None = None,
    ) -> bool:
        """按领取代次提交一次轮询。失败、证据不足和 finally 释放也走相同条件。"""
        with self._tx() as conn:
            return watch.complete(
                conn, user_id, conversation_id, task_id, task, owner,
                late_event=late_event,
            )

    def lock_terminal_and_derive_wakeup(
        self,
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
        wakeup_delay_seconds: float = 5.0,
        max_retries: int = 10,
        ack_timeout_seconds: float = 60.0,
        now: float | None = None,
        expected_task: dict[str, Any] | None = None,
        cancel_requested: bool = False,
    ) -> dict[str, Any]:
        """原子锁定终态并派生唯一 WAKEUP；拒绝时绝不回写调用方快照。"""
        with self._tx() as conn:
            return terminal.lock_and_derive(
                conn, user_id, conversation_id, task_id,
                owner=owner,
                terminal_state=terminal_state,
                state_version=state_version,
                evidence=evidence,
                proof_chain=proof_chain,
                result=result,
                wakeup_delay_seconds=wakeup_delay_seconds,
                max_retries=max_retries,
                ack_timeout_seconds=ack_timeout_seconds,
                now=now,
                expected_task=expected_task,
                cancel_requested=cancel_requested,
            )

    def claim_wakeup(
        self,
        user_id: str,
        conversation_id: str,
        wakeup_id: str,
        owner: str,
        lease_seconds: float,
        *,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        """领取到期的待投递通知并同步父任务。"""
        with self._tx() as conn:
            return wakeup.claim(
                conn, user_id, conversation_id, wakeup_id, owner, lease_seconds,
                now=now,
            )

    def ack_wakeup(
        self,
        user_id: str,
        conversation_id: str,
        wakeup_id: str,
        owner: str | None = None,
        *,
        now: float | None = None,
        expected_epoch: int | None = None,
    ) -> bool:
        """只有当前派发能 ACK；保留宿主省略 owner 的旧接口。"""
        with self._tx() as conn:
            return wakeup.ack(
                conn, user_id, conversation_id, wakeup_id, owner,
                now=now,
                expected_epoch=expected_epoch,
            )

    def complete_wakeup(
        self,
        user_id: str,
        conversation_id: str,
        wakeup_id: str,
        owner: str | None = None,
        *,
        now: float | None = None,
    ) -> bool:
        """ACK 是持久化投递凭证；恢复者可不带 owner，仅补齐 DONE 和父任务。"""
        now_ts = time.time() if now is None else float(now)
        now_iso = iso(now_ts)
        with self._tx() as conn:
            return wakeup.complete(
                conn, user_id, conversation_id, wakeup_id, owner,
                now_ts=now_ts,
                now_iso=now_iso,
            )

    def fail_wakeup(
        self,
        user_id: str,
        conversation_id: str,
        wakeup_id: str,
        owner: str | None,
        error: Any,
        *,
        now: float | None = None,
        max_retries: int | None = None,
        base_delay: float | None = None,
        expected_epoch: int | None = None,
    ) -> dict[str, Any] | None:
        """仅处理当前派发的失败，超时回收必须在锁内重验期限和派发代次。"""
        with self._tx() as conn:
            return wakeup.fail(
                conn, user_id, conversation_id, wakeup_id, owner, error,
                now=now,
                max_retries=max_retries,
                base_delay=base_delay,
                expected_epoch=expected_epoch,
            )

    def transition_execution_token(
        self,
        user_id: str,
        conversation_id: str,
        task_id: str,
        *,
        expected_version: int,
        new_state: str,
        owner: str | None = None,
        lease_seconds: float | None = None,
        reason: str | None = None,
        now: float | None = None,
        expected_epoch: int | None = None,
    ) -> dict[str, Any] | None:
        """校验令牌版本和持有权后交接执行权。"""
        desired = str(new_state or "").strip().upper()
        with self._tx() as conn:
            return watch.transition_execution_token(
                conn, user_id, conversation_id, task_id,
                expected_version=expected_version,
                desired=desired,
                owner=owner,
                lease_seconds=lease_seconds,
                reason=reason,
                now=now,
                expected_epoch=expected_epoch,
            )

    def record_late_event(
        self,
        user_id: str,
        conversation_id: str,
        task_id: str,
        event: dict[str, Any],
    ) -> bool:
        """在最新记录上追加迟到事件，不覆盖当前任务状态。"""
        with self._tx() as conn:
            return watch.record_late_event(conn, user_id, conversation_id, task_id, event)

    def upsert_family(
        self,
        user_id: str,
        conversation_id: str,
        family: str,
        record: dict[str, Any],
    ) -> None:
        """按用户、会话和任务族写入记录。"""
        key = str(family or "").strip()
        if not key:
            return
        payload = {
            **dict(record or {}),
            "family": key,
            "updatedAt": iso(),
        }
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO families(user_id, conversation_id, family, record_json, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(user_id, conversation_id, family) DO UPDATE SET
                    record_json = excluded.record_json,
                    updated_at = excluded.updated_at
                """,
                (
                    user_id,
                    conversation_id,
                    key,
                    json.dumps(payload, ensure_ascii=False, default=str),
                    time.time(),
                ),
            )

    def list_families(self, user_id: str | None = None) -> list[dict[str, Any]]:
        """列出任务族记录，可按用户筛选。"""
        query = "SELECT * FROM families"
        params: tuple[Any, ...] = ()
        if user_id is not None:
            query += " WHERE user_id = ?"
            params = (user_id,)
        query += " ORDER BY user_id, conversation_id, family"
        with self._lock:
            records = self._conn.execute(query, params).fetchall()
        families: list[dict[str, Any]] = []
        for row in records:
            try:
                record = json.loads(row["record_json"])
            except (TypeError, ValueError):
                record = {}
            if isinstance(record, dict):
                record["userId"] = row["user_id"]
                record["conversationId"] = row["conversation_id"]
                families.append(record)
        return families
