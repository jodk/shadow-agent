"""Agent 工具调用权限与用户审批协调器。"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional
from uuid import uuid4

from .long_tasks.payload import public_payload


class PermissionMode(str, Enum):
    """用户可选择的工具调用权限模式。"""

    FULL_ACCESS = "full_access"
    ASK_FOR_APPROVAL = "ask_for_approval"


@dataclass
class ApprovalRecord:
    """一次等待用户决定的工具调用。"""

    approval_id: str
    session_id: str
    tool_name: str
    arguments: dict[str, Any]
    call_id: str = ""
    created_at: float = field(default_factory=time.time)
    status: str = "pending"
    resolved_at: Optional[float] = None
    _future: asyncio.Future[bool] | None = field(default=None, repr=False)
    _emitter: Any = field(default=None, repr=False)

    def public_payload(self) -> dict[str, Any]:
        return {
            "approval_id": self.approval_id,
            "session_id": self.session_id,
            "tool_name": self.tool_name,
            "call_id": self.call_id,
            "arguments": public_payload(self.arguments),
            "status": self.status,
        }


class ApprovalManager:
    """在工具执行任务和 HTTP 审批接口之间传递一次性决定。"""

    def __init__(self, *, timeout_seconds: float = 300.0) -> None:
        self.timeout_seconds = max(1.0, float(timeout_seconds))
        self._records: dict[str, ApprovalRecord] = {}
        self._lock = asyncio.Lock()

    async def request(
        self,
        *,
        session_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        call_id: str = "",
        emitter: Any = None,
    ) -> tuple[bool, str, str]:
        """创建审批并等待结果，返回是否允许执行、状态和审批 ID。"""

        if not session_id or emitter is None:
            return False, "unavailable", ""

        loop = asyncio.get_running_loop()
        record = ApprovalRecord(
            approval_id=f"approval_{uuid4().hex}",
            session_id=session_id,
            tool_name=tool_name,
            arguments=dict(arguments),
            call_id=call_id,
            _future=loop.create_future(),
            _emitter=emitter,
        )
        async with self._lock:
            self._prune_locked()
            self._records[record.approval_id] = record

        emitter.emit("approval_required", record.public_payload())
        try:
            try:
                approved = await asyncio.wait_for(
                    asyncio.shield(record._future),
                    timeout=self.timeout_seconds,
                )
            except asyncio.TimeoutError:
                await self._resolve(record.approval_id, record.session_id, False, "expired")
                approved = False
            except asyncio.CancelledError:
                await self._resolve(record.approval_id, record.session_id, False, "cancelled")
                raise
            return bool(approved), record.status, record.approval_id
        finally:
            # 保留已解决记录一小段时间，便于前端处理重复点击和查询最终状态。
            async with self._lock:
                record._future = None
                self._prune_locked()

    async def decide(
        self,
        approval_id: str,
        *,
        session_id: str,
        approved: bool,
    ) -> dict[str, Any]:
        """批准或拒绝审批，错误状态由 API 映射为 404/409。"""

        async with self._lock:
            self._prune_locked()
            record = self._records.get(approval_id)
            if record is None or record.session_id != session_id:
                raise KeyError(approval_id)
            if record.status != "pending" or record._future is None:
                raise RuntimeError(record.status)
            record.status = "approved" if approved else "rejected"
            record.resolved_at = time.time()
            if not record._future.done():
                record._future.set_result(bool(approved))
            payload = record.public_payload()

        if record._emitter is not None:
            record._emitter.emit("approval_resolved", payload)
        return payload

    async def _resolve(
        self,
        approval_id: str,
        session_id: str,
        approved: bool,
        status: str,
    ) -> None:
        async with self._lock:
            record = self._records.get(approval_id)
            if (
                record is None
                or record.session_id != session_id
                or record.status != "pending"
            ):
                return
            record.status = status
            record.resolved_at = time.time()
            if record._future is not None and not record._future.done():
                record._future.set_result(bool(approved))
            payload = record.public_payload()
        if record._emitter is not None:
            record._emitter.emit("approval_resolved", payload)

    async def cancel_session(self, session_id: str) -> None:
        """删除会话或断开运行时前，释放该会话的所有等待调用。"""

        async with self._lock:
            pending = [
                record for record in self._records.values()
                if record.session_id == session_id and record.status == "pending"
            ]
            for record in pending:
                record.status = "cancelled"
                record.resolved_at = time.time()
                if record._future is not None and not record._future.done():
                    record._future.set_result(False)

    async def close(self) -> None:
        """释放所有等待中的工具调用。"""

        async with self._lock:
            for record in self._records.values():
                if record.status == "pending":
                    record.status = "cancelled"
                    record.resolved_at = time.time()
                    if record._future is not None and not record._future.done():
                        record._future.set_result(False)

    def _prune_locked(self) -> None:
        cutoff = time.time() - max(self.timeout_seconds, 60.0)
        self._records = {
            key: record
            for key, record in self._records.items()
            if record.status == "pending"
            or record.resolved_at is None
            or record.resolved_at >= cutoff
        }
