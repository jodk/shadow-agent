"""长任务管理投影、人工处置和受控补偿。

管理写操作只在任务库内先校验归属、管理版本和动作，再访问原连接。
补偿结果不确定时保留人工状态，绝不自动重放。
"""
from __future__ import annotations

import asyncio
import inspect
import time
from typing import Any, TYPE_CHECKING

from . import state_equiv
from .conn_ctx import conn_ctx_expired, decode_conn_ctx
from .mcp_client import MCPCallError
from .payload import (
    MCP_RESULT_KEYS,
    find_first,
    is_mcp_error,
    iter_nested_dicts,
    to_plain_data,
)
from .store import SQLiteTaskStore
from .task_rules import contract_hash, is_terminal_task, watch_paused

if TYPE_CHECKING:  # pragma: no cover
    from .manager import AsyncMCPTaskManager

_ALLOWED_ACTIONS = {"cancel", "resume", "ack", "retry_wakeup", "compensate"}
_BODY_KEYS = {
    "action", "reason", "confirm", "expectedStateVersion", "userId", "conversationId",
}
_SENSITIVE = (
    "bearer ", "password", "passwd", "secret", "token", "api_key", "apikey",
    "authorization",
)
_ERROR_TEXT = {
    "conn_ctx_expired": "连接凭据已失效",
    "credential_error": "连接凭据不可用",
    "conn_ctx_missing": "缺少可信连接",
    "max_retries_exceeded": "监听重试耗尽",
    "terminal_evidence_rejected": "终态证据未通过校验",
    "state_unknown": "监听状态待确认",
    "handle_mismatch": "任务身份证据冲突",
    "stale_state_version": "任务版本过旧",
    "wakeup_delivery_failed": "通知投递失败",
    "wakeup_ack_timeout": "通知确认超时",
    "compensation_unknown": "补偿结果不明，需人工确认",
    "compensation_failed": "补偿执行失败，需人工确认",
}


def _text(value: Any, *, limit: int = 500) -> str:
    text = str(value or "").strip()
    return text[:limit]


def _safe_reason(reason: Any) -> str:
    text = _text(reason)
    if not text:
        raise ValueError("reason 不能为空")
    if any(marker in text.lower() for marker in _SENSITIVE):
        raise ValueError("reason 不能包含凭据或令牌")
    return text


def _safe_value(value: Any, *, depth: int = 0) -> Any:
    if depth > 3:
        return "…"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value[:300]
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            name = str(key)
            normalized = "".join(ch for ch in name.lower() if ch.isalnum())
            if normalized in {
                "handle", "token", "secret", "password", "authorization", "headers",
                "connctx", "env", "credentials", "credentialsealed", "headerssealed",
            }:
                continue
            result[name] = _safe_value(item, depth=depth + 1)
        return result
    if isinstance(value, (list, tuple, set)):
        return [_safe_value(item, depth=depth + 1) for item in list(value)[:50]]
    return None


def _error_text(value: Any) -> str | None:
    if isinstance(value, dict):
        code = _text(value.get("type") or value.get("code"))
    else:
        code = _text(value)
    return _ERROR_TEXT.get(code, "监听异常") if code else None


def _progress(task: dict[str, Any]) -> int | float | None:
    value = task.get("progress")
    if value is None:
        value = find_first(
            task.get("lastResult"),
            ("progress", "percent", "completion", "completionPercent"),
        )
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number < 0:
        return 0
    number = min(100, number)
    return int(number) if number.is_integer() else number


def _safe_evidence(value: Any) -> dict[str, Any] | list[Any]:
    if not value:
        return []
    if isinstance(value, dict):
        allowed = {
            "state_field", "state_version", "result_ref", "result_version", "result_summary",
            "checksum", "output_fields", "business_completion", "state_event_id",
        }
        return {key: _safe_value(value[key]) for key in allowed if key in value}
    return _safe_value(value) if isinstance(value, list) else []


def _safe_proof_evidence(value: Any, *, depth: int = 0) -> Any:
    """保留 proof.py 参与摘要计算的字段，同时过滤连接与凭据内容。"""
    if depth > 5:
        return "…"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value[:1000]
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            name = str(key)
            normalized = "".join(ch for ch in name.lower() if ch.isalnum())
            if normalized in {
                "token", "secret", "password", "authorization", "headers",
                "connctx", "env", "credentials", "credentialsealed", "headerssealed",
            }:
                continue
            result[name] = _safe_proof_evidence(item, depth=depth + 1)
        return result
    if isinstance(value, (list, tuple, set)):
        return [
            _safe_proof_evidence(item, depth=depth + 1)
            for item in list(value)[:50]
        ]
    return None


def _safe_proof_chain(value: Any) -> dict[str, Any] | list[Any]:
    """按 proof.py 的 chain/step 结构输出，不把内部扩展字段整棵暴露。"""
    if not isinstance(value, dict):
        return []
    result: dict[str, Any] = {
        key: value[key] for key in ("genesis", "root", "length") if key in value
    }
    steps = value.get("steps")
    if isinstance(steps, list):
        safe_steps: list[dict[str, Any]] = []
        for step in steps[:50]:
            if not isinstance(step, dict):
                continue
            item = {
                key: step[key]
                for key in ("index", "prev", "hash", "timestamp")
                if key in step
            }
            # proof.verify_proof_chain 会用完整 evidence 重算 hash，不能只
            # 投影 state_field 等展示字段，否则管理端无法复核证明链。
            item["evidence"] = _safe_proof_evidence(step.get("evidence"))
            safe_steps.append(item)
        result["steps"] = safe_steps
    return result


def _terminal_state(task: dict[str, Any]) -> str | None:
    value = task.get("terminalState") or task.get("terminal_state")
    if value:
        return _text(value).upper()
    state = _text(task.get("state")).upper()
    return state if state in state_equiv.TERMINAL_STATES else None


def _contract(task: dict[str, Any]) -> dict[str, Any]:
    value = task.get("contract")
    return dict(value) if isinstance(value, dict) else {}


def _admin(task: dict[str, Any]) -> dict[str, Any]:
    value = task.get("admin")
    return dict(value) if isinstance(value, dict) else {}


def _admin_version(task: dict[str, Any]) -> int:
    value = task.get("adminVersion", 0)
    if isinstance(value, bool):
        return 0
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 0
    return max(0, parsed)


def _latest_intervention(task: dict[str, Any]) -> dict[str, Any]:
    admin = _admin(task)
    value = admin.get("intervention")
    if isinstance(value, dict):
        return _safe_value(value)
    audit = admin.get("audit")
    if isinstance(audit, list) and audit and isinstance(audit[-1], dict):
        return _safe_value(audit[-1])
    return {}


def _compensate_declared(task: dict[str, Any]) -> str | None:
    contract = _contract(task)
    value = contract.get("compensateTool") or task.get("compensateTool")
    return _text(value) or None


def _action_state(task: dict[str, Any]) -> str:
    value = _text(_admin(task).get("compensationState")).upper()
    return value if value in {"RUNNING", "UNKNOWN", "SUCCEEDED", "FAILED"} else ""


def _tool_registration(manager: "AsyncMCPTaskManager", name: str) -> dict[str, Any] | None:
    """只接受工具注册表中的精确原名，禁止模糊匹配或跨服务切换。"""
    tools = getattr(manager, "_tools", {})
    if not isinstance(tools, dict) or name not in tools:
        return None
    tool = tools[name]
    if getattr(tool, "name", name) != name:
        return None
    registration = getattr(tool, "connection_registration", None)
    return dict(registration) if isinstance(registration, dict) else None


def _route(value: dict[str, Any] | None) -> tuple[Any, ...]:
    value = value or {}
    return (
        value.get("server"),
        str(value.get("transport") or "").lower().replace("-", "_"),
        value.get("url"),
        value.get("command"),
        tuple(value.get("args") or []),
        value.get("on_behalf_of"),
        tuple(value.get("env_ref") or []),
        tuple(value.get("scope") or []),
        value.get("mode") or value.get("auth_mode"),
        tuple(sorted((value.get("headers") or {}).items())) if isinstance(value.get("headers"), dict) else (),
        tuple(sorted((value.get("env") or {}).items())) if isinstance(value.get("env"), dict) else (),
    )


def _declared_tool(contract: dict[str, Any], task: dict[str, Any], action: str) -> str:
    contract_name = _text(contract.get(f"{action}Tool"))
    task_name = _text(task.get(f"{action}Tool"))
    if contract_name and task_name and contract_name != task_name:
        return ""
    return contract_name or task_name


def _authorized_tool(
    manager: "AsyncMCPTaskManager", task: dict[str, Any], tool_name: str, action: str,
) -> tuple[bool, str]:
    contract = _contract(task)
    if not contract or not isinstance(contract.get("contractHash"), str):
        return False, "补偿契约不可用"
    if contract.get("contractHash") != contract_hash(contract):
        return False, "补偿契约校验失败"
    if tool_name != _declared_tool(contract, task, action):
        return False, "工具未在契约中声明"
    conn_ctx = task.get("connCtx")
    if not isinstance(conn_ctx, dict) or conn_ctx.get("captured_by") != "agent":
        return False, "缺少 Agent 固化连接"
    try:
        decoded = decode_conn_ctx(conn_ctx)
    except Exception:
        return False, "连接凭据不可解封"
    if not isinstance(decoded, dict) or conn_ctx_expired(decoded):
        return False, "连接凭据已失效"
    registration = _tool_registration(manager, tool_name)
    if registration is None or _route(decoded) != _route(registration):
        return False, "原服务连接未注册或路由已变化"
    captured_scope = {str(item) for item in decoded.get("scope") or []}
    current_scope = {str(item) for item in registration.get("scope") or []}
    accepted = {
        f"{action}:{tool_name}", f"long_task:{action}", f"task:{action}", action,
    }
    if not captured_scope.intersection(accepted) or not current_scope.intersection(accepted):
        return False, "本机授权范围不足"
    return True, ""


def project_task(task: dict[str, Any], manager: "AsyncMCPTaskManager" | None = None) -> dict[str, Any]:
    """返回管理 API 唯一允许的安全投影。"""
    if str(task.get("kind") or "WATCH").upper() != "WATCH":
        return {}
    terminal = _terminal_state(task)
    paused = watch_paused(task)
    wakeup_state = _text(task.get("wakeupState")).upper() or None
    compensation_state = _action_state(task)
    actions: list[str] = []
    if not terminal:
        if paused:
            actions.extend(["resume", "cancel", "ack"])
        else:
            actions.append("cancel")
    if wakeup_state == "FAILED" and not task.get("terminalNotifiedAt"):
        actions.append("retry_wakeup")
    compensate_tool = _compensate_declared(task)
    if terminal in {"FAILED", "CANCELED", "CANCELLED"} and not compensation_state and compensate_tool:
        if manager is None or _authorized_tool(manager, task, compensate_tool, "compensate")[0]:
            actions.append("compensate")
    if paused or wakeup_state == "FAILED" or compensation_state in {"RUNNING", "UNKNOWN", "FAILED"}:
        if "ack" not in actions:
            actions.append("ack")
    admin_version = _admin_version(task)
    return {
        "id": task.get("id"),
        "userId": task.get("userId"),
        "conversationId": task.get("conversationId"),
        "kind": "WATCH",
        "state": "NEEDS_HUMAN" if paused or compensation_state in {"RUNNING", "UNKNOWN", "FAILED"} else task.get("state"),
        # stateVersion 保留主控字段名，但它是本地管理 CAS 版本。
        "stateVersion": admin_version,
        "adminVersion": admin_version,
        "terminalState": terminal,
        "progress": _progress(task),
        "retryCount": task.get("retryCount", 0),
        "lastError": _error_text(task.get("lastError")),
        "evidence": _safe_evidence(task.get("evidence")),
        "proofChain": _safe_proof_chain(task.get("proofChain")),
        "wakeupState": wakeup_state,
        "intervention": _latest_intervention(task),
        "actions": list(dict.fromkeys(actions)),
        "compensateTool": compensate_tool,
    }


def _append_audit(task: dict[str, Any], action: str, reason: str, result: str) -> None:
    admin = _admin(task)
    audit = admin.get("audit")
    if not isinstance(audit, list):
        audit = []
    audit.append({
        "at": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()),
        "actor": "local-admin",
        "action": action,
        "reason": reason,
        "result": result,
    })
    admin["audit"] = audit[-50:]
    admin["intervention"] = {"reason": reason, "action": action, "result": result}
    task["admin"] = admin


def _validate_body(body: Any) -> tuple[str, str, int, str, str]:
    if not isinstance(body, dict) or set(body) != _BODY_KEYS:
        raise ValueError("处置请求字段不完整或包含未知字段")
    action = _text(body.get("action")).lower()
    if action not in _ALLOWED_ACTIONS:
        raise ValueError("不支持的处置动作")
    if body.get("confirm") is not True:
        raise ValueError("处置必须明确确认")
    reason = _safe_reason(body.get("reason"))
    expected = body.get("expectedStateVersion")
    if isinstance(expected, bool) or not isinstance(expected, int):
        raise ValueError("expectedStateVersion 无效")
    user_id = _text(body.get("userId"))
    conversation_id = _text(body.get("conversationId"))
    if not user_id or not conversation_id:
        raise ValueError("用户和会话不能为空")
    return action, reason, expected, user_id, conversation_id


def _remote_payload(value: Any) -> dict[str, Any]:
    plain = to_plain_data(value)
    if is_mcp_error(plain):
        raise MCPCallError("mcp_call_failed", "side effect tool reported an error", retryable=False)
    if isinstance(plain, dict):
        for mapping in iter_nested_dicts(plain, child_keys=MCP_RESULT_KEYS):
            if any(key in mapping for key in (
                "compensated", "undo_ref", "undoRef", "canceled", "cancelled",
            )):
                return dict(mapping)
        return plain
    return {}


async def _call_side_effect(
    manager: "AsyncMCPTaskManager", tool_name: str, args: dict[str, Any], conn_ctx: dict[str, Any],
) -> dict[str, Any]:
    callback = manager._mcp_call
    kwargs: dict[str, Any] = {
        "conn_ctx": conn_ctx,
        "timeout_seconds": manager._call_timeout_seconds,
        "exact": True,
    }
    try:
        parameters = inspect.signature(callback).parameters
        accepts_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in parameters.values())
        if not accepts_kwargs:
            kwargs = {key: value for key, value in kwargs.items() if key in parameters}
    except (TypeError, ValueError):
        pass
    return _remote_payload(
        await asyncio.wait_for(callback(tool_name, args, **kwargs), timeout=manager._call_timeout_seconds)
    )


def _edit(
    manager: "AsyncMCPTaskManager", user_id: str, conversation_id: str, task_id: str,
    version: int | None = None, *, retry_wakeup: bool = False,
):
    if not isinstance(manager.store, SQLiteTaskStore):
        raise ValueError("当前任务库不支持安全人工处置")
    return manager.store.edit_watch(
        user_id, conversation_id, task_id, version=version, retry_wakeup=retry_wakeup,
    )


def _identity_args(task: dict[str, Any], reason: str, *, compensate: bool) -> dict[str, Any]:
    handle = _text(task.get("handle") or _contract(task).get("handle"))
    if handle:
        return {"handle": handle, "reason": reason}
    if compensate:
        raise ValueError("补偿任务缺少 handle")
    task_key = _text(task.get("taskKey") or task.get("task_key") or _contract(task).get("taskKey"))
    if not task_key:
        raise ValueError("任务缺少 handle 或 task_key")
    return {"task_key": task_key, "reason": reason}


async def intervene(manager: "AsyncMCPTaskManager", task_id: str, body: dict[str, Any]) -> dict[str, Any]:
    action, reason, expected_version, user_id, conversation_id = _validate_body(body)
    task = manager.store.get(user_id, conversation_id, str(task_id))
    if not isinstance(task, dict) or str(task.get("kind") or "WATCH").upper() != "WATCH":
        raise ValueError("任务不存在")
    if _text(task.get("userId")) != user_id or _text(task.get("conversationId")) != conversation_id:
        raise ValueError("任务归属不匹配")
    if _admin_version(task) != expected_version:
        raise ValueError("任务版本已变化，请刷新")
    projection = project_task(task, manager)
    if action not in projection.get("actions", []):
        raise ValueError("当前状态不允许该处置动作")

    manager._intervening += 1
    try:
        task_id = str(task_id)
        if action == "retry_wakeup":
            with _edit(manager, user_id, conversation_id, task_id, expected_version, retry_wakeup=True) as current:
                _append_audit(current, action, reason, "requested")
            return project_task(manager.store.get(user_id, conversation_id, task_id) or task, manager)

        if action == "resume":
            with _edit(manager, user_id, conversation_id, task_id, expected_version) as current:
                if is_terminal_task(current):
                    raise ValueError("已锁定终态的任务不能恢复")
                current["schedulerState"] = "PENDING"
                current["state"] = current.get("lastNormalizedState") or "PENDING"
                current["nextCheckAt"] = 0
                current["lastError"] = None
                current["retryCount"] = 0
                _append_audit(current, action, reason, "resumed")
            return project_task(manager.store.get(user_id, conversation_id, task_id) or task, manager)

        if action == "ack":
            with _edit(manager, user_id, conversation_id, task_id, expected_version) as current:
                _append_audit(current, action, reason, "acknowledged")
                current.setdefault("admin", {})["acknowledgedAt"] = time.strftime(
                    "%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(),
                )
            return project_task(manager.store.get(user_id, conversation_id, task_id) or task, manager)

        if action == "cancel":
            with _edit(manager, user_id, conversation_id, task_id, expected_version) as current:
                if is_terminal_task(current):
                    raise ValueError("任务已锁定终态")
                _append_audit(current, action, reason, "local_stop")
            fresh = manager.store.get(user_id, conversation_id, task_id)
            if fresh is None:
                raise ValueError("任务不存在")
            result = await manager._finalize_with_internal_evidence(
                user_id,
                conversation_id,
                fresh,
                terminal_state="CANCELED",
                evidence={
                    "state_field": "CANCELED",
                    "state_version": fresh.get("stateVersion"),
                    "result_summary": "本地已停止监听",
                    "business_completion": "canceled",
                    "state_event_id": f"admin-cancel:{task_id}",
                },
                result={"status": "CANCELED", "message": "本地已停止监听"},
                now=time.time(),
                cancel_requested=True,
            )
            if not result or not result.get("locked"):
                raise ValueError("任务已被其他执行者更新")
            contract = _contract(fresh)
            cancel_tool = _declared_tool(contract, fresh, "cancel")
            remote_status = "NOT_REQUESTED"
            if cancel_tool:
                allowed, why = _authorized_tool(manager, fresh, cancel_tool, "cancel")
                if allowed:
                    try:
                        decoded = decode_conn_ctx(fresh.get("connCtx"))
                        await _call_side_effect(
                            manager, cancel_tool, _identity_args(fresh, reason, compensate=False), decoded or {},
                        )
                        remote_status = "ACCEPTED"
                    except asyncio.CancelledError:
                        remote_status = "UNKNOWN"
                    except Exception:
                        remote_status = "UNKNOWN"
                else:
                    remote_status = "NOT_REQUESTED"
                    _ = why
            with _edit(manager, user_id, conversation_id, task_id) as current:
                admin = _admin(current)
                admin["remoteCancel"] = remote_status
                current["admin"] = admin
            return project_task(manager.store.get(user_id, conversation_id, task_id) or fresh, manager)

        # compensate
        terminal = _terminal_state(task)
        if terminal not in {"FAILED", "CANCELED", "CANCELLED"}:
            raise ValueError("只有失败或已取消任务允许补偿")
        tool_name = _compensate_declared(task)
        allowed, why = _authorized_tool(manager, task, tool_name or "", "compensate")
        if not allowed:
            raise ValueError(why)
        # 句柄是补偿工具唯一允许的任务身份，缺失时不能先占位再制造
        # UNKNOWN 记录，否则管理端会误以为远端曾经收到过补偿请求。
        _identity_args(task, reason, compensate=True)
        with _edit(manager, user_id, conversation_id, task_id, expected_version) as current:
            if _action_state(current):
                raise ValueError("补偿已占位或已经结束")
            admin = _admin(current)
            admin["compensationState"] = "RUNNING"
            admin["compensationStartedAt"] = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
            current["admin"] = admin
            _append_audit(current, action, reason, "started")
        fresh = manager.store.get(user_id, conversation_id, task_id)
        remote_status = "UNKNOWN"
        undo_ref: str | None = None
        cancelled = False
        try:
            decoded = decode_conn_ctx(fresh.get("connCtx") if fresh else None)
            response = await _call_side_effect(
                manager,
                tool_name or "",
                _identity_args(fresh or {}, reason, compensate=True),
                decoded or {},
            )
            compensated = response.get("compensated")
            if type(compensated) is not bool:
                raise ValueError("补偿响应缺少严格布尔 compensated")
            if not compensated:
                remote_status = "FAILED"
            else:
                ref = response.get("undo_ref")
                if not isinstance(ref, str) or not ref.strip():
                    raise ValueError("补偿成功响应缺少 undo_ref")
                remote_status = "SUCCEEDED"
                undo_ref = ref.strip()[:300]
        except asyncio.CancelledError:
            remote_status = "UNKNOWN"
            cancelled = True
        except Exception:
            remote_status = "UNKNOWN"
        finally:
            # 占位已提交后无论远端如何结束，都写入最终可观察状态。
            with _edit(manager, user_id, conversation_id, task_id) as current:
                admin = _admin(current)
                admin["compensationState"] = remote_status
                if undo_ref:
                    admin["undo_ref"] = undo_ref
                admin["compensationFinishedAt"] = time.strftime(
                    "%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(),
                )
                current["admin"] = admin
                _append_audit(current, action, reason, remote_status.lower())
        updated = manager.store.get(user_id, conversation_id, task_id) or task
        projection = project_task(updated, manager)
        projection["compensated"] = remote_status == "SUCCEEDED"
        projection["undo_ref"] = undo_ref
        if cancelled:
            raise asyncio.CancelledError
        return projection
    finally:
        manager._intervening -= 1
