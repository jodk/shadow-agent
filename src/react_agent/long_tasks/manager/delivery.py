"""WAKEUP 的领取、幂等投递、ACK 后恢复与旧终态回调。"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from ..store import AsyncTaskStore, SQLiteTaskStore
from ..task_rules import as_int, number, owns_lease
from ..wakeup import WakeupAdapter
from .poll import lease_options

logger = logging.getLogger(__package__)

TerminalTaskCallback = Callable[[str, str, dict[str, Any], str, Any], Awaitable[None] | None]


class _Runtime(Protocol):
    """投递前读取当前宿主适配器、回调及租约参数。"""

    store: AsyncTaskStore
    _owner: str
    _lease_seconds: float
    wakeup_adapter: WakeupAdapter | None
    terminal_callback: TerminalTaskCallback | None


def wakeup_due(wakeup: dict[str, Any], now: float) -> bool:
    """扫描和领取前复核使用同一个 ACK 窗口与租约到期条件。"""
    state = str(wakeup.get("state") or "").upper()
    if state == "PENDING":
        return number(wakeup.get("nextCheckAt"), 0.0) <= now
    if state == "DISPATCHING":
        started = number(wakeup.get("dispatchStartedAt"), 0.0)
        ack_timeout = number(wakeup.get("ackTimeoutSeconds"), 60.0)
        return max(started + ack_timeout, number(wakeup.get("leaseUntil"))) <= now
    return state == "ACKED"


async def invoke_terminal_callback(
    callback: TerminalTaskCallback | None,
    user_id: str,
    conversation_id: str,
    task: dict[str, Any],
    state: str,
    result: Any,
) -> bool:
    """调用同步或异步的旧回调；缺失和抛错均不算 ACK。"""
    if callback is None:
        return False
    try:
        outcome = callback(user_id, conversation_id, dict(task), state, result)
        if isinstance(outcome, Awaitable):
            await outcome
        return True
    except Exception:
        # 旧回调抛错不撤销已锁定的终态，也不能视作宿主 ACK。
        logger.warning(
            "Legacy terminal callback failed task_id=%s state=%s",
            task.get("id"),
            state,
        )
        return False


class DeliverySteps:
    """WAKEUP 图节点。先确认宿主 ACK，再单独提交 DONE。"""

    def __init__(self, runtime: _Runtime) -> None:
        self._runtime = runtime

    async def _wakeup_prepare(self, state: dict[str, Any]) -> dict[str, Any]:
        user_id = str(state["user_id"])
        conversation_id = str(state["conversation_id"])
        wakeup_id = str(state["wakeup_id"])
        wakeup = self._runtime.store.get(user_id, conversation_id, wakeup_id)
        if not isinstance(wakeup, dict):
            return {**state, "done": True}
        now = time.time()
        state_name = str(wakeup.get("state") or "").upper()

        if state_name == "ACKED":
            # ACK 和 DONE 是两次提交。崩溃恢复只能补 DONE，绝不能再次进入投递节点。
            return {**state, "wakeup": wakeup, "acked": True, "done": False}

        if state_name == "DISPATCHING":
            ack_timeout = number(wakeup.get("ackTimeoutSeconds"), 60.0)
            if not wakeup_due(wakeup, now):
                return {**state, "now": now, "done": True}
            # 等 ACK 窗口与租约均过期，仓库再次检查后才扣减重试额度。
            self._runtime.store.fail_wakeup(
                user_id,
                conversation_id,
                wakeup_id,
                None,
                {
                    "type": "wakeup_ack_timeout",
                    "message": f"host did not acknowledge within {ack_timeout:g}s",
                },
                max_retries=as_int(wakeup.get("maxRetries"), 10),
                base_delay=number(wakeup.get("firstDelaySeconds"), 5.0),
                **lease_options(self._runtime.store, wakeup),
            )
            return {**state, "now": now, "done": True}

        if state_name != "PENDING":
            return {**state, "now": now, "done": True}
        if number(wakeup.get("nextCheckAt"), 0.0) > now:
            return {**state, "now": now, "done": True}

        claimed = self._runtime.store.claim_wakeup(
            user_id,
            conversation_id,
            wakeup_id,
            self._runtime._owner,
            self._runtime._lease_seconds,
        )
        if claimed is None:
            return {**state, "now": now, "done": True}

        payload = self._build_wakeup_payload(claimed)
        claimed_full = {**claimed, "userId": user_id, "conversationId": conversation_id}
        return {
            **state,
            "now": now,
            "wakeup": claimed_full,
            "payload": payload,
            "done": False,
        }

    async def _wakeup_deliver(self, state: dict[str, Any]) -> dict[str, Any]:
        user_id = str(state["user_id"])
        conversation_id = str(state["conversation_id"])
        wakeup_id = str(state["wakeup_id"])
        claimed = dict(state.get("wakeup") or {})
        payload = dict(state.get("payload") or {})

        # 领取与投递是两个图节点；若期间发生接管，旧节点不能再调用宿主。
        if isinstance(self._runtime.store, SQLiteTaskStore):
            current = self._runtime.store.get(user_id, conversation_id, wakeup_id)
            if (
                not current
                or current.get("state") != "DISPATCHING"
                or not owns_lease(
                    current, self._runtime._owner, time.time(), as_int(claimed.get("leaseEpoch"))
                )
            ):
                return {**state, "done": True}

        delivered = False
        error: Any = None
        adapter = self._runtime.wakeup_adapter
        try:
            if adapter is not None:
                delivered = bool(
                    await adapter.deliver(user_id, conversation_id, dict(claimed), payload)
                )
                if not delivered:
                    error = {
                        "type": "wakeup_not_acknowledged",
                        "message": "adapter returned False",
                    }
            elif self._runtime.terminal_callback is not None:
                delivered = await self._deliver_via_legacy_callback(
                    user_id,
                    conversation_id,
                    claimed,
                    payload,
                )
                if not delivered:
                    error = {
                        "type": "wakeup_not_acknowledged",
                        "message": "callback delivery failed",
                    }
            else:
                error = {
                    "type": "wakeup_adapter_missing",
                    "message": "no wakeup adapter configured",
                }
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            delivered = False
            error = {
                "type": "wakeup_delivery_error",
                "exceptionType": type(exc).__name__,
                "message": "wakeup delivery failed",
            }
            logger.warning(
                "Wakeup delivery error conversation_id=%s wakeup_id=%s error=%s",
                conversation_id,
                wakeup_id,
                type(exc).__name__,
            )

        return {**state, "delivered": delivered, "error": error}

    async def _wakeup_complete(self, state: dict[str, Any]) -> dict[str, Any]:
        user_id = str(state["user_id"])
        conversation_id = str(state["conversation_id"])
        wakeup_id = str(state["wakeup_id"])
        claimed = dict(state.get("wakeup") or {})
        recovered = bool(state.get("acked"))
        if not recovered and not self._runtime.store.ack_wakeup(
            user_id,
            conversation_id,
            wakeup_id,
            owner=self._runtime._owner,
            **lease_options(self._runtime.store, claimed),
        ):
            return {**state, "done": True}
        if not self._runtime.store.complete_wakeup(
            user_id, conversation_id, wakeup_id, owner=None if recovered else self._runtime._owner
        ):
            return {**state, "done": True}
        logger.info(
            "Wakeup delivered conversation_id=%s wakeup_id=%s wakeup_key=%s",
            conversation_id,
            wakeup_id,
            claimed.get("wakeupKey"),
        )
        return {**state, "done": True}

    async def _wakeup_fail(self, state: dict[str, Any]) -> dict[str, Any]:
        user_id = str(state["user_id"])
        conversation_id = str(state["conversation_id"])
        wakeup_id = str(state["wakeup_id"])
        claimed = dict(state.get("wakeup") or {})
        self._runtime.store.fail_wakeup(
            user_id,
            conversation_id,
            wakeup_id,
            self._runtime._owner,
            state.get("error") or {"type": "wakeup_delivery_failed"},
            max_retries=as_int(claimed.get("maxRetries"), 10),
            base_delay=number(claimed.get("firstDelaySeconds"), 5.0),
            **lease_options(self._runtime.store, claimed),
        )
        return {**state, "done": True}

    def _build_wakeup_payload(self, wakeup: dict[str, Any]) -> dict[str, Any]:
        terminal_state = str(wakeup.get("terminalState") or wakeup.get("status") or "").strip()
        return {
            "wakeupKey": wakeup.get("wakeupKey"),
            "wakeupTaskId": wakeup.get("id"),
            "watchTaskId": wakeup.get("watchTaskId"),
            "taskId": wakeup.get("taskId") or wakeup.get("taskKey") or wakeup.get("handle") or "",
            "monitorTool": wakeup.get("monitorTool") or wakeup.get("watchTool") or "",
            "watchTool": wakeup.get("watchTool") or wakeup.get("monitorTool") or "",
            "family": wakeup.get("family") or "",
            "taskKey": wakeup.get("taskKey") or "",
            "handle": wakeup.get("handle") or "",
            "stateVersion": wakeup.get("stateVersion"),
            "terminalState": terminal_state,
            "status": terminal_state,
            "evidence": wakeup.get("evidence"),
            "proofChain": wakeup.get("proofChain"),
            "result": wakeup.get("result"),
        }

    async def _deliver_via_legacy_callback(
        self,
        user_id: str,
        conversation_id: str,
        wakeup: dict[str, Any],
        payload: dict[str, Any],
    ) -> bool:
        if self._runtime.terminal_callback is None:
            return False
        watch_task_id = str(wakeup.get("watchTaskId") or "")
        parent = (
            self._runtime.store.get(user_id, conversation_id, watch_task_id)
            if watch_task_id
            else None
        )
        task_for_callback = (
            dict(parent)
            if isinstance(parent, dict)
            else {
                "id": wakeup.get("watchTaskId"),
                "taskId": payload.get("taskId"),
                "monitorTool": payload.get("monitorTool"),
                "wakeupKey": payload.get("wakeupKey"),
                "family": payload.get("family"),
                "taskKey": payload.get("taskKey"),
                "handle": payload.get("handle"),
                "stateVersion": payload.get("stateVersion"),
                "terminalState": payload.get("terminalState"),
                "evidence": payload.get("evidence"),
                "proofChain": payload.get("proofChain"),
            }
        )
        task_for_callback.update(
            {
                "wakeupKey": payload.get("wakeupKey"),
                "wakeupTaskId": payload.get("wakeupTaskId"),
                "terminalState": payload.get("terminalState"),
                "evidence": payload.get("evidence"),
                "proofChain": payload.get("proofChain"),
            }
        )
        return await invoke_terminal_callback(
            self._runtime.terminal_callback,
            user_id,
            conversation_id,
            task_for_callback,
            str(payload.get("terminalState") or ""),
            payload.get("result"),
        )
