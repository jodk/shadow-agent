"""WATCH 图节点：校验合同和执行权、调用 MCP、判断证据并路由提交。"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from .. import proof, state_equiv
from ..conn_ctx import conn_ctx_expired
from ..mcp_client import MCPCallError
from ..nominator import SUPPORTED_SPEC_VERSION
from ..store import AsyncTaskStore, SQLiteTaskStore
from ..task_rules import (
    as_int,
    contract_hash,
    is_terminal_task,
    iso,
    owns_lease,
    task_deadline_passed,
)
from .poll import Poll
from .terminal import Terminal

# 缺少工具或连接凭证时不能安全重试，改为记录结构化失败并通知原会话。
_NON_RETRYABLE_MCP_CODES = {
    "conn_ctx_missing",
    "conn_ctx_expired",
    "credential_error",
    "invalid_conn_ctx",
    "unsupported_transport",
    "tool_not_found",
    "tool_not_invocable",
    "mcp_adapter_unavailable",
}


def _compare_versions(candidate: Any, current: Any) -> int | None:
    """比较单调版本：-1 过旧，0 相等，1 更新；不可比时返回 None。"""
    if candidate is None or current is None:
        return None

    def key(value: Any) -> tuple[int, Any] | None:
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            return (0, float(value))
        text = str(value).strip()
        if not text:
            return None
        try:
            return (0, float(text))
        except ValueError:
            return (1, text)

    left = key(candidate)
    right = key(current)
    if left is None or right is None:
        return None
    if left[0] != right[0]:
        return None
    if left[1] < right[1]:
        return -1
    if left[1] > right[1]:
        return 1
    return 0


def _contract_hash_valid(contract: dict[str, Any]) -> bool:
    stored = contract.get("contractHash")
    if not stored:
        return True
    return str(stored) == contract_hash(contract)


class _Runtime(Protocol):
    """执行 MCP 前读取当前工具、调用函数和超时设置。"""

    store: AsyncTaskStore
    _owner: str
    _tools: dict[str, Any]
    _call_timeout_seconds: float
    _mcp_call: Callable[..., Awaitable[Any]]


class WatchSteps:
    """WATCH 图只调用已捕获的连接或旧工具，不调用模型。"""

    def __init__(self, runtime: _Runtime, poll: Poll, terminal: Terminal) -> None:
        self._runtime = runtime
        self._poll = poll
        self._terminal = terminal

    async def _watch_validate_contract(self, state: dict[str, Any]) -> dict[str, Any]:
        user_id = str(state["user_id"])
        conversation_id = str(state["conversation_id"])
        task = dict(state.get("task") or {})
        now = float(state.get("now") or time.time())
        contract = task.get("contract") if isinstance(task.get("contract"), dict) else {}

        spec_version = str(
            contract.get("specVersion") or task.get("specVersion") or SUPPORTED_SPEC_VERSION
        )
        if spec_version != SUPPORTED_SPEC_VERSION:
            await self._terminal.finalize_internal_failure(
                user_id,
                conversation_id,
                task,
                terminal_state="FAILED",
                code="contract_version_mismatch",
                message=f"unsupported contract specVersion: {spec_version}",
                now=now,
            )
            return {**state, "done": True}
        if contract and not _contract_hash_valid(contract):
            await self._terminal.finalize_internal_failure(
                user_id,
                conversation_id,
                task,
                terminal_state="FAILED",
                code="contract_hash_mismatch",
                message="contract integrity check failed",
                now=now,
            )
            return {**state, "done": True}
        return {**state, "task": task, "contract": contract, "done": False}

    async def _watch_acquire_token(self, state: dict[str, Any]) -> dict[str, Any]:
        user_id = str(state["user_id"])
        conversation_id = str(state["conversation_id"])
        task_id = str(state["task_id"])
        task = dict(state.get("task") or {})
        now = float(state.get("now") or time.time())

        if not self._poll.supports_execution_token():
            return {**state, "done": False}

        token_ok, token_result = self._poll.ensure_execution_token(task)
        if not token_ok:
            if token_result == "token_released":
                await self._terminal.finalize_internal_failure(
                    user_id,
                    conversation_id,
                    task,
                    terminal_state="FAILED",
                    code="execution_token_released",
                    message="execution token was released before the task reached a terminal state",
                    now=now,
                )
                return {**state, "done": True}
            self._poll.record_scheduler_retry(
                user_id,
                conversation_id,
                task,
                {"type": "execution_token_conflict", "reason": token_result},
                now,
            )
            return {**state, "done": True}

        fresh = self._runtime.store.get(user_id, conversation_id, task_id)
        # 不能把接管者的新快照当作本轮任务继续执行，即使两个进程的 owner 相同。
        if not fresh or fresh.get("leaseEpoch") != task.get("leaseEpoch"):
            return {**state, "done": True}
        task = {**fresh, "userId": user_id, "conversationId": conversation_id}
        if not self._poll.execution_token_valid(task, time.time()):
            self._poll.record_scheduler_retry(
                user_id,
                conversation_id,
                task,
                {"type": "execution_token_not_owned"},
                now,
            )
            return {**state, "done": True}
        return {**state, "task": task, "done": False}

    async def _watch_check_preconditions(self, state: dict[str, Any]) -> dict[str, Any]:
        user_id = str(state["user_id"])
        conversation_id = str(state["conversation_id"])
        task = dict(state.get("task") or {})
        contract = dict(state.get("contract") or {})
        now = float(state.get("now") or time.time())

        # 超时优先于外部调用，无需再次访问连接器。
        if task_deadline_passed(task, now):
            await self._terminal.finalize_timeout(user_id, conversation_id, task, now)
            return {**state, "done": True}

        # 只使用 Agent 登记的连接上下文；旧任务可回退到已注册工具。
        conn_ctx = task.get("connCtx")
        if isinstance(conn_ctx, dict) and conn_ctx:
            if conn_ctx_expired(conn_ctx, now=now):
                await self._terminal.finalize_internal_failure(
                    user_id,
                    conversation_id,
                    task,
                    terminal_state="FAILED",
                    code="conn_ctx_expired",
                    message="captured connection context has expired; re-authorization is required",
                    now=now,
                )
                return {**state, "done": True}
        elif not self._has_legacy_fallback(task):
            await self._terminal.finalize_internal_failure(
                user_id,
                conversation_id,
                task,
                terminal_state="FAILED",
                code="conn_ctx_missing",
                message="task has no agent-captured connection context and no fallback tool",
                now=now,
            )
            return {**state, "done": True}

        watch_tool = str(
            task.get("watchTool") or task.get("monitorTool") or contract.get("watchTool") or ""
        ).strip()
        if not watch_tool:
            await self._terminal.finalize_internal_failure(
                user_id,
                conversation_id,
                task,
                terminal_state="FAILED",
                code="watch_tool_missing",
                message="run contract does not declare a watchTool",
                now=now,
            )
            return {**state, "done": True}

        watch_args = self._build_watch_args(task, contract)
        return {
            **state,
            "conn_ctx": conn_ctx if isinstance(conn_ctx, dict) and conn_ctx else None,
            "watch_tool": watch_tool,
            "watch_args": watch_args,
            "done": False,
        }

    async def _watch_call_tool(self, state: dict[str, Any]) -> dict[str, Any]:
        user_id = str(state["user_id"])
        conversation_id = str(state["conversation_id"])
        task = dict(state.get("task") or {})
        conn_ctx = state.get("conn_ctx")
        captured = conn_ctx if isinstance(conn_ctx, dict) and conn_ctx else None
        watch_tool = str(state.get("watch_tool") or "")
        watch_args = dict(state.get("watch_args") or {})

        # 图节点之间可能已发生取消或接管。调用前复核；返回后还要在事务内再验。
        if isinstance(self._runtime.store, SQLiteTaskStore):
            current = self._runtime.store.get(user_id, conversation_id, str(task["id"]))
            now = time.time()
            if (
                not current
                or is_terminal_task(current)
                or not owns_lease(
                    current, self._runtime._owner, now, as_int(task.get("leaseEpoch"))
                )
                or current.get("executionToken") != task.get("executionToken")
                or not self._poll.execution_token_valid(current, now)
            ):
                return {**state, "done": True}
        try:
            result = await self._runtime._mcp_call(
                watch_tool,
                watch_args,
                conn_ctx=captured,
                timeout_seconds=self._runtime._call_timeout_seconds,
                fallback_tools=None if captured else self._runtime._tools,
            )
        except MCPCallError as exc:
            await self._handle_watch_error(
                user_id,
                conversation_id,
                task,
                exc,
                time.time(),
            )
            return {**state, "done": True}
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            wrapped = MCPCallError(
                "mcp_call_failed",
                f"MCP watch call failed: {type(exc).__name__}",
                retryable=True,
                details={"tool": watch_tool, "exceptionType": type(exc).__name__},
            )
            await self._handle_watch_error(
                user_id,
                conversation_id,
                task,
                wrapped,
                time.time(),
            )
            return {**state, "done": True}

        return {**state, "result": result, "now": time.time(), "done": False}

    async def _watch_process_result(self, state: dict[str, Any]) -> dict[str, Any]:
        user_id = str(state["user_id"])
        conversation_id = str(state["conversation_id"])
        task = dict(state.get("task") or {})
        contract = dict(state.get("contract") or {})
        result = state.get("result")
        now = float(state.get("now") or time.time())

        # 按合同只提取一次业务状态，避免把外层请求的 OK 当成任务成功。
        evidence = proof.extract_evidence(result, contract=contract)
        status_raw = evidence.get("state_field")
        raw_state_version = evidence.get("state_version")
        expected_handle = str(contract.get("handle") or task.get("handle") or "").strip()
        returned_handle = evidence.get("handle")
        terminal_definition = task.get("terminal")
        if not isinstance(terminal_definition, dict):
            terminal_definition = (
                contract.get("terminal") if isinstance(contract.get("terminal"), dict) else None
            )
        normalized = state_equiv.normalize_state(status_raw, terminal_definition)

        current_version = task.get("stateVersion")
        effective_version = raw_state_version if raw_state_version is not None else current_version
        version_cmp = _compare_versions(effective_version, current_version)

        # 身份不符或版本过旧时只记审计，不能采纳对方的状态或调度建议。
        rejection = None
        if (
            expected_handle
            and returned_handle is not None
            and str(returned_handle).strip() != expected_handle
        ):
            rejection = {"type": "handle_mismatch"}
        elif version_cmp is not None and version_cmp < 0:
            rejection = {
                "type": "stale_state_version",
                "stateVersion": effective_version,
                "currentStateVersion": current_version,
            }
        if rejection:
            event = {"at": iso(now), **rejection}
            if rejection["type"] == "stale_state_version":
                event["externalState"] = normalized.get("external")
            task["lastCheckedAt"] = iso(now)
            task["lastError"] = rejection
            self._poll.reschedule(user_id, conversation_id, task, contract, now, late_event=event)
            return {**state, "terminal_pending": False, "done": True}

        retry_after = proof.extract_retry_after(result)
        interval = proof.extract_poll_interval(result)
        if interval is not None:
            # 即使与合同初值相同，显式间隔也替代后续策略退避。只更新任务快照。
            task["pollIntervalSeconds"] = interval
            task["pollIntervalOverridden"] = True

        if normalized.get("terminal"):
            # 外部状态名不是完成凭证。缺失或互相矛盾的证据只触发后续确认，
            # 不能写入成功结果、扩展证明链或派生 WAKEUP。
            terminal_state = str(normalized.get("state") or "FAILED").upper()
            legacy = bool(contract.get("legacy")) or bool(task.get("legacy"))
            min_sources = int(contract.get("minEvidenceSources") or (1 if legacy else 2))
            evidence_required = task.get("evidenceRequired")
            if evidence_required is None:
                evidence_required = contract.get("evidenceRequired")
            validation = proof.validate_terminal_evidence(
                evidence,
                evidence_required=evidence_required,
                state_version=effective_version,
                result_version=evidence.get("result_version"),
                min_sources=min_sources,
                terminal_state=terminal_state,
            )
            if not validation.get("ok"):
                self._poll.record_evidence_rejection(
                    user_id,
                    conversation_id,
                    task,
                    terminal_state=terminal_state,
                    state_version=effective_version,
                    validation=validation,
                    now=now,
                    contract=contract,
                    retry_after=retry_after,
                )
                return {**state, "terminal_pending": False, "done": True}

            proof_bundle = proof.build_terminal_proof(
                task.get("proofChain"),
                evidence,
                validation,
                terminal_state=terminal_state,
                timestamp=iso(now),
            )
            return {
                **state,
                "terminal_state": terminal_state,
                "state_version": effective_version,
                "evidence": evidence,
                "proof_chain": proof_bundle["chain"],
                "result": result,
                "terminal_pending": True,
                "done": False,
            }

        # 旧版本已在上面拒绝；不可比的版本仍按旧协议接收。
        exceeded = self._poll.record_result(
            user_id,
            conversation_id,
            task,
            contract=contract,
            normalized=normalized,
            result=result,
            state_version=raw_state_version,
            retry_after=retry_after,
            now=now,
        )
        if exceeded is not None:
            await self._terminal.finalize_internal_failure(
                user_id,
                conversation_id,
                task,
                terminal_state="FAILED",
                code="max_retries_exceeded",
                message=f"task reported RETRYING more than {exceeded} times",
                now=now,
            )
        return {**state, "terminal_pending": False, "done": True}

    async def _watch_lock_terminal(self, state: dict[str, Any]) -> dict[str, Any]:
        user_id = str(state["user_id"])
        conversation_id = str(state["conversation_id"])
        task = dict(state.get("task") or {})
        contract = dict(state.get("contract") or {})
        now = float(state.get("now") or time.time())
        lock_result = await self._terminal.lock_terminal(
            user_id,
            conversation_id,
            task,
            terminal_state=str(state.get("terminal_state") or "FAILED").upper(),
            state_version=state.get("state_version"),
            evidence=dict(state.get("evidence") or {}),
            proof_chain=state.get("proof_chain") or {},
            result=state.get("result"),
            contract=contract,
            now=now,
        )
        return {**state, "lock_result": lock_result, "done": True}

    def _has_legacy_fallback(self, task: dict[str, Any]) -> bool:
        watch_tool = str(task.get("watchTool") or task.get("monitorTool") or "")
        return bool(watch_tool and self._runtime._tools.get(watch_tool) is not None)

    def _build_watch_args(self, task: dict[str, Any], contract: dict[str, Any]) -> dict[str, Any]:
        args = task.get("watchArgs")
        if not isinstance(args, dict):
            args = task.get("monitorArgs")
        if not isinstance(args, dict):
            args = contract.get("watchArgs") if isinstance(contract.get("watchArgs"), dict) else {}
        watch_args = dict(args or {})
        handle = str(task.get("handle") or contract.get("handle") or "").strip()
        task_key = str(task.get("taskKey") or contract.get("taskKey") or "").strip()
        if handle:
            watch_args.setdefault("handle", handle)
        elif task_key:
            watch_args.setdefault("task_key", task_key)
            watch_args.setdefault("taskId", task_key)
        watch_args["since_state_version"] = task.get("stateVersion", 0)
        return watch_args

    async def _handle_watch_error(
        self,
        user_id: str,
        conversation_id: str,
        task: dict[str, Any],
        error: MCPCallError,
        now: float,
    ) -> None:
        error_dict = error.to_dict()
        code, message = error.code, error.message
        if error.retryable and error.code not in _NON_RETRYABLE_MCP_CODES:
            exceeded = self._poll.retry_call(user_id, conversation_id, task, error_dict, now)
            if exceeded is None:
                return
            code = "max_retries_exceeded"
            message = f"watch call failed more than {exceeded} times: {error.code}"

        await self._terminal.finalize_internal_failure(
            user_id,
            conversation_id,
            task,
            terminal_state="FAILED",
            code=code,
            message=message,
            now=now,
            extra_evidence={"error": error_dict},
        )
