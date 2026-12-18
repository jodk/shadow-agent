"""统一提交外部终态和内部失败、超时、取消证明，兼容不派生通知的旧仓库。"""

from __future__ import annotations

import logging
from typing import Any, Protocol

from .. import proof
from ..store import AsyncTaskStore, SQLiteTaskStore
from ..task_rules import as_int, iso, number, wakeup_key
from .delivery import TerminalTaskCallback, invoke_terminal_callback
from .poll import Poll

logger = logging.getLogger(__package__)


class _Runtime(Protocol):
    """锁定时读取当前仓库、持有者与兼容回调。"""

    store: AsyncTaskStore
    _owner: str
    terminal_callback: TerminalTaskCallback | None


class Terminal:
    """以仓库锁定结果决定是否直接回调；拒绝和重复都不能走旧写入。"""

    def __init__(self, runtime: _Runtime, poll: Poll) -> None:
        self._runtime = runtime
        self._poll = poll

    async def lock_terminal(
        self,
        user_id: str,
        conversation_id: str,
        task: dict[str, Any],
        *,
        terminal_state: str,
        state_version: Any,
        evidence: dict[str, Any],
        proof_chain: dict[str, Any],
        result: Any,
        contract: dict[str, Any],
        now: float,
        cancel_requested: bool = False,
    ) -> dict[str, Any] | None:
        """原子锁定并派生 WAKEUP；仅无原子能力或返回 None 时回退。"""
        task_id = str(task.get("id") or "")
        policy = contract.get("policy") if isinstance(contract.get("policy"), dict) else {}
        wakeup_delay = number(policy.get("wakeup_first_delay_seconds"), 5.0)
        max_retries = as_int(policy.get("max_retries"), 10)
        ack_timeout = number(policy.get("ack_timeout_seconds"), 60.0)

        lock_result: dict[str, Any] | None = None
        if (
            type(self._runtime.store).lock_terminal_and_derive_wakeup
            is not AsyncTaskStore.lock_terminal_and_derive_wakeup
        ):
            # 内部失败也只提交一次，不能在终态 CAS 前无条件覆盖新调度。
            options: dict[str, Any] = {"now": now}
            if isinstance(self._runtime.store, SQLiteTaskStore):
                options = {"expected_task": task, "cancel_requested": cancel_requested}
            lock_result = self._runtime.store.lock_terminal_and_derive_wakeup(
                user_id,
                conversation_id,
                task_id,
                owner=self._runtime._owner,
                terminal_state=terminal_state,
                state_version=state_version,
                evidence=evidence,
                proof_chain=proof_chain,
                result=result,
                wakeup_delay_seconds=wakeup_delay,
                max_retries=max_retries,
                ack_timeout_seconds=ack_timeout,
                **options,
            )

        if lock_result is None:
            # 兼容没有原子派生能力的旧自定义仓库。
            legacy_task = dict(task)
            legacy_task.update(
                {
                    "terminalLockedAt": iso(now),
                    "terminalLockedBy": self._runtime._owner,
                    "terminalState": terminal_state,
                    "state": terminal_state,
                    "lastNormalizedState": terminal_state,
                    "schedulerState": "DONE",
                    "stateVersion": state_version
                    if state_version is not None
                    else task.get("stateVersion"),
                    "evidence": evidence,
                    "proofChain": proof_chain,
                    "lastResult": result,
                    "lastCheckedAt": iso(now),
                    "nextCheckAt": None,
                    "wakeupKey": wakeup_key(user_id, conversation_id, task, state_version),
                    "leaseOwner": None,
                    "leaseUntil": 0,
                    "updatedAt": iso(now),
                }
            )
            token = dict(legacy_task.get("executionToken") or {})
            legacy_task["executionToken"] = {
                **token,
                "state": "RELEASED",
                "version": as_int(token.get("version"), 0) + 1,
                "holder": None,
                "leaseUntil": 0,
                "updatedAt": iso(now),
            }
            self._runtime.store.update(user_id, conversation_id, legacy_task)
            await invoke_terminal_callback(
                self._runtime.terminal_callback,
                user_id,
                conversation_id,
                legacy_task,
                terminal_state,
                result,
            )
            return {"locked": True, "task": legacy_task, "wakeup": None}

        if lock_result.get("locked"):
            terminal_task = (
                lock_result.get("task") if isinstance(lock_result.get("task"), dict) else task
            )
            logger.info(
                "Async task terminal locked user_id=%s conversation_id=%s task_id=%s "
                "state=%s state_version=%s wakeup_task_id=%s",
                user_id,
                conversation_id,
                task_id,
                terminal_state,
                state_version,
                lock_result.get("wakeupTaskId"),
            )
            # 已派生 WAKEUP 时不得在 WATCH 中重复回调。
            if not lock_result.get("wakeup"):
                await invoke_terminal_callback(
                    self._runtime.terminal_callback,
                    user_id,
                    conversation_id,
                    terminal_task,
                    terminal_state,
                    result,
                )
            return lock_result

        reason = str(lock_result.get("reason") or "")
        if lock_result.get("duplicate"):
            logger.info(
                "Async task duplicate terminal ignored task_id=%s state=%s",
                task_id,
                terminal_state,
            )
            return lock_result

        logger.warning(
            "Async task terminal lock rejected task_id=%s reason=%s",
            task_id,
            reason,
        )
        if reason == "stale_version" and not cancel_requested:
            updated = dict(task)
            updated["lastError"] = {"type": f"terminal_lock_{reason}", **lock_result}
            self._poll.reschedule(user_id, conversation_id, updated, contract, now)
        return lock_result

    async def finalize_timeout(
        self,
        user_id: str,
        conversation_id: str,
        task: dict[str, Any],
        now: float,
    ) -> None:
        """构造超时证据，不再访问远端。"""
        timeout_seconds = number(
            task.get("timeoutSeconds") or (task.get("contract") or {}).get("timeoutSeconds"),
            0.0,
        )
        evidence = {
            "state_field": "TIMEOUT",
            "state_version": task.get("stateVersion"),
            "result_summary": f"task exceeded its timeout of {timeout_seconds:g}s",
            "business_completion": "timeout",
            "state_event_id": f"timeout:{task.get('id')}",
            "handle": task.get("handle"),
        }
        await self.finalize_with_internal_evidence(
            user_id,
            conversation_id,
            task,
            terminal_state="TIMEOUT",
            evidence={key: value for key, value in evidence.items() if value not in (None, "")},
            result={
                "status": "TIMEOUT",
                "message": evidence["result_summary"],
                "taskId": task.get("taskId") or task.get("taskKey") or task.get("handle") or "",
            },
            now=now,
        )

    async def finalize_internal_failure(
        self,
        user_id: str,
        conversation_id: str,
        task: dict[str, Any],
        *,
        terminal_state: str,
        code: str,
        message: str,
        now: float,
        extra_evidence: dict[str, Any] | None = None,
    ) -> None:
        """用结构化错误作为失败证据。"""
        evidence: dict[str, Any] = {
            "state_field": terminal_state,
            "state_version": task.get("stateVersion"),
            "result_summary": message,
            "business_completion": "failure",
            "state_event_id": f"{code}:{task.get('id')}",
            "handle": task.get("handle"),
            "error": {"code": code, "message": message},
        }
        if extra_evidence:
            evidence.update(extra_evidence)
        evidence = {key: value for key, value in evidence.items() if value not in (None, "")}
        result = {
            "status": terminal_state,
            "error": {"code": code, "message": message},
        }
        await self.finalize_with_internal_evidence(
            user_id,
            conversation_id,
            task,
            terminal_state=terminal_state,
            evidence=evidence,
            result=result,
            now=now,
        )

    async def finalize_with_internal_evidence(
        self,
        user_id: str,
        conversation_id: str,
        task: dict[str, Any],
        *,
        terminal_state: str,
        evidence: dict[str, Any],
        result: Any,
        now: float,
        cancel_requested: bool = False,
    ) -> dict[str, Any] | None:
        """为本地事件补齐证明链后走同一终态锁。"""
        contract = task.get("contract") if isinstance(task.get("contract"), dict) else {}
        state_version = task.get("stateVersion", 0)
        # 内部超时、取消、失败没有连接器侧证据，仍需建立可复算的证明链。
        validation = proof.validate_terminal_evidence(
            evidence,
            evidence_required=[],
            state_version=state_version,
            result_version=evidence.get("result_version"),
            min_sources=2,
        )
        if not validation.get("ok"):
            # 仅为内部事件补足状态、摘要和业务结论。
            evidence = {
                **evidence,
                "state_field": terminal_state,
                "result_summary": str(evidence.get("result_summary") or terminal_state),
                "business_completion": "failure",
            }
            validation = proof.validate_terminal_evidence(
                evidence,
                evidence_required=[],
                state_version=state_version,
                result_version=evidence.get("result_version"),
                min_sources=2,
            )
        proof_bundle = proof.build_terminal_proof(
            task.get("proofChain"),
            evidence,
            validation,
            terminal_state=terminal_state,
            timestamp=iso(now),
        )
        return await self.lock_terminal(
            user_id,
            conversation_id,
            task,
            terminal_state=terminal_state,
            state_version=state_version,
            evidence=evidence,
            proof_chain=proof_bundle["chain"],
            result=result,
            contract=contract,
            now=now,
            cancel_requested=cancel_requested,
        )
