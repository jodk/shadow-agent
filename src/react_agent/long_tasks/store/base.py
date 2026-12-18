"""长任务持久化接口与标识校验，不依赖具体数据库。"""
from __future__ import annotations

import re
from abc import ABC, abstractmethod
from typing import Any

_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]+$")


def validate_user_id(user_id: str) -> str:
    """校验用户标识，拒绝空值、路径段和非法字符。"""
    if not user_id or user_id in (".", "..") or not _ID_PATTERN.fullmatch(user_id):
        raise ValueError("invalid userId")
    return user_id


def validate_conversation_id(conversation_id: str) -> str:
    """校验会话标识，拒绝空值、路径段和非法字符。"""
    if (
        not conversation_id
        or conversation_id in (".", "..")
        or not _ID_PATTERN.fullmatch(conversation_id)
    ):
        raise ValueError("invalid conversationId")
    return conversation_id


class AsyncTaskStore(ABC):
    """任务持久化与调度租约接口；可选原子操作为旧实现保留默认行为。"""

    @abstractmethod
    def upsert(self, user_id: str, conversation_id: str, task: dict[str, Any]) -> None:
        """写入任务，不用过期快照覆盖已推进的记录。"""

    @abstractmethod
    def get(self, user_id: str, conversation_id: str, task_id: str) -> dict[str, Any] | None:
        """按用户、会话和任务 ID 查询。"""

    @abstractmethod
    def list(self, user_id: str | None = None) -> list[dict[str, Any]]:
        """按创建时间和 ID 列出任务，可按用户筛选。"""

    @abstractmethod
    def update(self, user_id: str, conversation_id: str, task: dict[str, Any]) -> None:
        """通过与 upsert 相同的条件更新任务。"""

    @abstractmethod
    def find_by_dedup_key(
        self, user_id: str, conversation_id: str, dedup_key: str
    ) -> dict[str, Any] | None:
        """返回同一用户和会话中最早登记的匹配任务。"""

    @abstractmethod
    def claim(
        self,
        user_id: str,
        conversation_id: str,
        task_id: str,
        owner: str,
        lease_seconds: float,
    ) -> dict[str, Any] | None:
        """尝试领取 WATCH 并取得轮询租约。"""

    @abstractmethod
    def complete(
        self,
        user_id: str,
        conversation_id: str,
        task_id: str,
        task: dict[str, Any],
        owner: str,
    ) -> bool:
        """提交本次轮询结果并交还租约。"""

    # 可选的高级操作

    def register_once(
        self, user_id: str, conversation_id: str, task: dict[str, Any]
    ) -> dict[str, Any]:
        """保留旧自定义仓库的登记流程；有并发写入的仓库应实现原子版本。"""
        key = str(task.get("dedupKey") or "")
        if key:
            existing = self.find_by_dedup_key(user_id, conversation_id, key)
            if existing is not None:
                return existing
        self.upsert(user_id, conversation_id, task)
        return task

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
    ) -> dict[str, Any] | None:
        """在同一事务中锁定终态并派生通知；未实现时返回 None。"""
        return None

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
        return None

    def ack_wakeup(
        self,
        user_id: str,
        conversation_id: str,
        wakeup_id: str,
        owner: str | None = None,
        *,
        now: float | None = None,
    ) -> bool:
        """持久化本次派发的投递确认。"""
        return False

    def complete_wakeup(
        self,
        user_id: str,
        conversation_id: str,
        wakeup_id: str,
        owner: str | None = None,
        *,
        now: float | None = None,
    ) -> bool:
        """完成已确认的通知并同步父任务。"""
        return False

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
    ) -> dict[str, Any] | None:
        """记录投递失败并按重试策略重排通知。"""
        return None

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
    ) -> dict[str, Any] | None:
        """校验令牌版本和持有权后交接执行权。"""
        return None

    def record_late_event(
        self,
        user_id: str,
        conversation_id: str,
        task_id: str,
        event: dict[str, Any],
    ) -> bool:
        """在最新记录上追加迟到事件，不覆盖当前任务状态。"""
        return False

    def upsert_family(
        self,
        user_id: str,
        conversation_id: str,
        family: str,
        record: dict[str, Any],
    ) -> None:
        """按用户、会话和任务族写入记录。"""
        return None

    def list_families(self, user_id: str | None = None) -> list[dict[str, Any]]:
        """列出任务族记录，可按用户筛选。"""
        return []
