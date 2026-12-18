"""WATCH 令牌交接、重试、非终态提交及异常释放；不发起终态事务。"""

from __future__ import annotations

import logging
from contextlib import suppress
from typing import Any, Protocol

from ..store import AsyncTaskStore, SQLiteTaskStore
from ..task_rules import as_int, is_terminal_task, iso, number

logger = logging.getLogger(__package__)

DEFAULT_MAX_POLL_DELAY_SECONDS = 3600.0


class _Runtime(Protocol):
    """令牌和轮询提交使用当前仓库及调度参数。"""

    store: AsyncTaskStore
    _owner: str
    _lease_seconds: float
    _scan_interval_seconds: float


def lease_options(store: AsyncTaskStore, task: dict[str, Any]) -> dict[str, Any]:
    """只向支持代次的 SQLite 传扩展参数，保留第三方 Store 原方法签名。"""
    if isinstance(store, SQLiteTaskStore):
        return {"expected_epoch": as_int(task.get("leaseEpoch"))}
    return {}


def _count_retry(task: dict[str, Any], policy: dict[str, Any]) -> int | None:
    """递增当前快照的重试次数；只有超限时才返回上限（可能为零）。"""
    task["retryCount"] = as_int(task.get("retryCount"), 0) + 1
    limit = as_int(policy.get("max_retries"), 10)
    return limit if task["retryCount"] > limit else None


class Poll:
    """对本轮领取快照操作，重试耗尽时由 WATCH 决定如何锁定终态。"""

    def __init__(self, runtime: _Runtime) -> None:
        self._runtime = runtime

    def supports_execution_token(self) -> bool:
        """第三方仓库未覆盖令牌方法时仍走旧领取流程。"""
        return (
            type(self._runtime.store).transition_execution_token
            is not AsyncTaskStore.transition_execution_token
        )

    def ensure_execution_token(
        self,
        task: dict[str, Any],
    ) -> tuple[bool, Any]:
        """按版本 CAS 交接执行权；旧领取不得续租或接管新一轮的令牌。"""
        user_id = str(task.get("userId") or "")
        conversation_id = str(task.get("conversationId") or "")
        task_id = str(task.get("id") or "")
        raw_token = task.get("executionToken")
        token = dict(raw_token) if isinstance(raw_token, dict) else {"state": "IDLE", "version": 0}
        state = str(token.get("state") or "IDLE").upper()
        version = as_int(token.get("version"), 0)

        if state == "RELEASED":
            return False, "token_released"

        if state not in {"IDLE", "HELD_LLM", "HANDOFF", "HELD_SCHED"}:
            return False, f"token_invalid_state:{state}"

        if state in {"IDLE", "HELD_LLM"}:
            intermediate = self._runtime.store.transition_execution_token(
                user_id,
                conversation_id,
                task_id,
                expected_version=version,
                new_state="HANDOFF",
                owner=self._runtime._owner,
                reason="handoff_to_scheduler",
                **lease_options(self._runtime.store, task),
            )
            if intermediate is None:
                return False, "token_handoff_conflict"
            version = as_int(intermediate.get("version"), version + 1)

        renewing = state == "HELD_SCHED"
        updated = self._runtime.store.transition_execution_token(
            user_id,
            conversation_id,
            task_id,
            expected_version=version,
            new_state="HELD_SCHED",
            owner=self._runtime._owner,
            lease_seconds=self._runtime._lease_seconds,
            reason="lease_renew" if renewing else "scheduler_acquired",
            **lease_options(self._runtime.store, task),
        )
        if updated is None:
            return False, "token_lease_conflict" if renewing else "token_acquire_conflict"
        return True, updated

    def execution_token_valid(self, task: dict[str, Any], now: float) -> bool:
        """令牌必须由当前调度者持有，且未超时。"""
        token = task.get("executionToken")
        if not isinstance(token, dict):
            return False
        state = str(token.get("state") or "").upper()
        if state != "HELD_SCHED":
            return False
        holder = str(token.get("holder") or "")
        if holder and holder != self._runtime._owner:
            return False
        lease_until = number(token.get("leaseUntil"), 0.0)
        return lease_until <= 0 or lease_until > now

    def record_result(
        self,
        user_id: str,
        conversation_id: str,
        task: dict[str, Any],
        *,
        contract: dict[str, Any],
        normalized: dict[str, Any],
        result: Any,
        state_version: Any,
        retry_after: float | None,
        now: float,
    ) -> int | None:
        """提交已通过身份和版本校验的非终态；超限时保留快照供调用方锁定。"""
        task["lastStatus"] = normalized.get("external")
        task["lastNormalizedState"] = normalized.get("state")
        task["state"] = normalized.get("state")
        task["lastResult"] = result
        task["lastCheckedAt"] = iso(now)
        task["schedulerState"] = "PENDING"
        if state_version is not None:
            task["stateVersion"] = state_version

        exception = normalized.get("exception")
        if exception:
            # 未知状态按待确认处理，不阻塞其他任务。
            task["lastError"] = exception
            exceptions = task.get("stateExceptions")
            if not isinstance(exceptions, list):
                exceptions = []
            exceptions.append({"at": iso(now), **exception})
            task["stateExceptions"] = exceptions[-20:]
        else:
            task["lastError"] = None

        if normalized.get("state") == "RETRYING":
            policy = contract.get("policy") if isinstance(contract.get("policy"), dict) else {}
            exceeded = _count_retry(task, policy)
            if exceeded is not None:
                return exceeded
        else:
            task["retryCount"] = 0

        task["pollCount"] = as_int(task.get("pollCount"), 0) + 1
        self.reschedule(user_id, conversation_id, task, contract, now, retry_after)
        return None

    def retry_call(
        self,
        user_id: str,
        conversation_id: str,
        task: dict[str, Any],
        error: dict[str, Any],
        now: float,
    ) -> int | None:
        """可恢复的调用错误单独指数退避；超限时不再提交非终态。"""
        contract = task.get("contract") if isinstance(task.get("contract"), dict) else {}
        policy = contract.get("policy") if isinstance(contract.get("policy"), dict) else {}
        exceeded = _count_retry(task, policy)
        task["lastError"] = error
        task["lastCheckedAt"] = iso(now)
        if exceeded is not None:
            return exceeded

        base = self._poll_base(task, policy)
        max_delay = number(policy.get("max_delay_seconds"), DEFAULT_MAX_POLL_DELAY_SECONDS)
        delay = min(
            max_delay if max_delay > 0 else DEFAULT_MAX_POLL_DELAY_SECONDS,
            base * (2 ** (task["retryCount"] - 1)),
        )
        task["nextCheckAt"] = now + delay
        task["schedulerState"] = "PENDING"
        task["updatedAt"] = iso(now)
        self._finish_poll(user_id, conversation_id, task)
        return None

    def record_evidence_rejection(
        self,
        user_id: str,
        conversation_id: str,
        task: dict[str, Any],
        *,
        terminal_state: str,
        state_version: Any,
        validation: dict[str, Any],
        now: float,
        contract: dict[str, Any],
        retry_after: float | None,
    ) -> None:
        """证据不足只记录拒绝原因，不采纳终态版本或证明链。"""
        updated = dict(task)
        rejection = {
            "at": iso(now),
            "terminalState": terminal_state,
            "stateVersion": state_version,
            "reasons": list(validation.get("reasons") or []),
            "missing": list(validation.get("missing") or []),
            "conflicts": list(validation.get("conflicts") or []),
            "sourceCount": validation.get("sourceCount"),
            "minSources": validation.get("minSources"),
        }
        rejections = updated.get("evidenceRejections")
        if not isinstance(rejections, list):
            rejections = []
        rejections.append(rejection)
        updated["evidenceRejections"] = rejections[-20:]
        updated["lastError"] = {
            "type": "terminal_evidence_rejected",
            "reasons": rejection["reasons"],
            "missing": rejection["missing"],
            "conflicts": rejection["conflicts"],
        }
        updated["lastStatus"] = task.get("lastStatus")
        updated["lastCheckedAt"] = iso(now)
        self.reschedule(user_id, conversation_id, updated, contract, now, retry_after)

    def reschedule(
        self,
        user_id: str,
        conversation_id: str,
        task: dict[str, Any],
        contract: dict[str, Any],
        now: float,
        retry_after: float | None = None,
        *,
        late_event: dict[str, Any] | None = None,
    ) -> None:
        """按轮询策略安排下次检查，迟到事件与快照一起交给仓库。"""
        task["schedulerState"] = "PENDING"
        task["nextCheckAt"] = now + self._next_poll_delay(task, contract, retry_after)
        task["updatedAt"] = iso(now)
        self._finish_poll(user_id, conversation_id, task, late_event=late_event)

    @staticmethod
    def _poll_base(task: dict[str, Any], policy: dict[str, Any]) -> float:
        interval = number(task.get("pollIntervalSeconds"), 10.0)
        if not task.get("pollIntervalOverridden"):
            interval = number(policy.get("poll_interval_seconds"), interval)
        return interval if interval > 0 else 10.0

    def _next_poll_delay(
        self,
        task: dict[str, Any],
        contract: dict[str, Any],
        retry_after: float | None,
    ) -> float:
        if retry_after is not None and retry_after > 0:
            return float(retry_after)
        policy = contract.get("policy") if isinstance(contract.get("policy"), dict) else {}
        base = self._poll_base(task, policy)
        if task.get("pollIntervalOverridden"):
            return base
        backoff = str(policy.get("backoff") or "fixed").strip().lower()
        max_delay = number(policy.get("max_delay_seconds"), DEFAULT_MAX_POLL_DELAY_SECONDS)
        if max_delay <= 0:
            max_delay = DEFAULT_MAX_POLL_DELAY_SECONDS
        poll_count = max(0, as_int(task.get("pollCount"), 0))

        if backoff == "exponential":
            delay = base * (2 ** min(poll_count, 6))
            return float(min(max_delay, delay))
        if backoff == "ladder":
            ladder = policy.get("ladder")
            if not isinstance(ladder, list):
                schema = policy.get("schema") if isinstance(policy.get("schema"), dict) else {}
                ladder = schema.get("ladder") if isinstance(schema, dict) else None
            if isinstance(ladder, list) and ladder:
                with suppress(TypeError, ValueError):
                    index = min(poll_count, len(ladder) - 1)
                    return float(min(max_delay, float(ladder[index])))
            ladder_default = [base, base * 2, base * 5, base * 10, base * 30]
            return float(min(max_delay, ladder_default[min(poll_count, len(ladder_default) - 1)]))
        return float(min(max_delay, base))

    def record_scheduler_retry(
        self,
        user_id: str,
        conversation_id: str,
        task: dict[str, Any],
        error: dict[str, Any],
        now: float,
    ) -> None:
        """令牌冲突按扫描周期短暂退避，不扣减外部调用的重试额度。"""
        updated = dict(task)
        updated["lastError"] = error
        updated["schedulerState"] = "PENDING"
        updated["nextCheckAt"] = now + min(5.0, self._runtime._scan_interval_seconds * 5)
        updated["updatedAt"] = iso(now)
        self._finish_poll(user_id, conversation_id, updated)

    def _finish_poll(
        self,
        user_id: str,
        conversation_id: str,
        task: dict[str, Any],
        *,
        late_event: dict[str, Any] | None = None,
    ) -> None:
        """统一提交非终态与错误重试；CAS 失败即丢弃，不再按旧状态安排下一轮。"""
        task["leaseOwner"] = None
        task["leaseUntil"] = 0
        options = (
            {"late_event": late_event}
            if late_event and isinstance(self._runtime.store, SQLiteTaskStore)
            else {}
        )
        if not self._runtime.store.complete(
            user_id, conversation_id, str(task["id"]), task, self._runtime._owner, **options
        ):
            logger.info("Discarded stale WATCH result task_id=%s", task["id"])
        elif late_event and not options:
            self._runtime.store.record_late_event(
                user_id, conversation_id, str(task["id"]), late_event
            )

    def release_watch_lease(
        self, user_id: str, conversation_id: str, claimed: dict[str, Any]
    ) -> None:
        """仅异常或中断时仍有租约；不能用重新读取的新代次替旧图释放租约。"""
        task_id = str(claimed["id"])
        try:
            current = self._runtime.store.get(user_id, conversation_id, task_id)
            if not current or is_terminal_task(current):
                return
            if (
                current.get("leaseOwner") != self._runtime._owner
                or current.get("leaseEpoch") != claimed.get("leaseEpoch")
            ):
                return
            if str(current.get("schedulerState") or "").upper() == "DISPATCHING":
                current["schedulerState"] = "PENDING"
                current["state"] = current.get("lastNormalizedState") or "PENDING"
            self._finish_poll(user_id, conversation_id, current)
        except Exception:
            logger.debug("Unable to release watch lease task_id=%s", task_id, exc_info=True)
