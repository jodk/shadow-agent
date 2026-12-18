"""将声明、监听参数和终态定义固化为带摘要的 WATCH 合同。"""
from __future__ import annotations

from typing import Any

from .. import state_equiv
from ..payload import find_first
from ..task_rules import contract_hash, iso
from .declaration import SUPPORTED_SPEC_VERSION, _text, field_value, parse_watch_tool
from .policy import resolve_policy, resolve_timeout

_WATCH_ARGS_KEYS = (
    "watchArgs",
    "watch_args",
    "pollArgs",
    "poll_args",
    "monitorArgs",
    "monitor_args",
    "listenerArgs",
    "listener_args",
)
_TERMINAL_KEYS = ("terminalStates", "terminal_states", "finalStates", "final_states")


def _string_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if isinstance(value, (list, tuple, set)):
        return [str(item).strip() for item in value if str(item).strip()]
    return [str(value).strip()] if str(value).strip() else []


def normalize_terminal_definition(
    declaration: dict[str, Any] | None,
    result: Any | None = None,
) -> dict[str, list[str]]:
    """将新旧终态定义整理成成功、失败、取消三组，供状态机比较。"""
    declaration = declaration or {}
    raw_terminal = declaration.get("terminal")
    if isinstance(raw_terminal, dict):
        success = _string_list(raw_terminal.get("success"))
        failure = _string_list(raw_terminal.get("failure"))
        canceled = _string_list(raw_terminal.get("canceled") or raw_terminal.get("cancelled"))
        if success or failure or canceled:
            return {
                "success": success or ["SUCCEEDED"],
                "failure": failure,
                "canceled": canceled,
            }

    legacy_states: list[str] = []
    if result is not None:
        legacy_states = _string_list(find_first(result, _TERMINAL_KEYS))
    if not legacy_states:
        legacy_states = _string_list(declaration.get("terminalStates"))
    if legacy_states:
        success: list[str] = []
        failure: list[str] = []
        canceled: list[str] = []
        for item in legacy_states:
            normalized = state_equiv.normalize_state(item)["state"]
            if normalized in {"FAILED", "TIMEOUT"}:
                failure.append(item)
            elif normalized == "CANCELED":
                canceled.append(item)
            else:
                # 仅兼容旧协议显式列出的终态词，不能把任意未知状态视作成功。
                success.append(item)
        return {"success": success, "failure": failure, "canceled": canceled}

    return {
        "success": ["SUCCEEDED", "SUCCESS", "COMPLETED", "DONE", "FINISHED"],
        "failure": ["FAILED", "ERROR", "FAILURE", "TIMEOUT"],
        "canceled": ["CANCELED", "CANCELLED", "TERMINATED"],
    }


def build_watch_args(
    *,
    declaration: dict[str, Any] | None,
    identity: dict[str, str],
    result: Any,
    submit_args: Any,
    legacy: bool = False,
    state_version: Any = 0,
) -> dict[str, Any]:
    """复制参数模板并补齐任务身份及增量版本，不就地改变提交参数。"""
    declaration = declaration or {}
    template = field_value(declaration, None if legacy else result, _WATCH_ARGS_KEYS)
    args = dict(template) if isinstance(template, dict) else {}
    if not args and isinstance(submit_args, dict):
        # 没有显式 watchArgs/pollArgs 时，提交参数是最安全的兼容回退。
        args = dict(submit_args)
    handle = identity.get("handle") or ""
    task_key = identity.get("taskKey") or ""
    if handle:
        args.setdefault("handle", handle)
    elif task_key:
        args.setdefault("task_key", task_key)
        args.setdefault("taskId", task_key)
    args.setdefault("since_state_version", state_version)
    return args


def build_contract(
    *,
    declaration: dict[str, Any] | None,
    result: Any,
    submit_tool: str,
    submit_args: Any,
    identity: dict[str, str],
    legacy: bool = False,
    now: float | None = None,
) -> dict[str, Any]:
    """生成监听合同并计算摘要；新版至少两种证据源，旧版沿用单源门槛。"""
    declaration = declaration or {}
    watch_tool = parse_watch_tool(declaration, result if not legacy else None)
    terminal = normalize_terminal_definition(declaration, result)
    policy = resolve_policy(declaration, result, legacy=legacy)
    evidence = declaration.get("evidenceRequired")
    if not legacy:
        evidence = evidence or declaration.get("evidence_required")
    evidence_required = _string_list(evidence)
    auth_mode = _text(declaration.get("authMode") or declaration.get("auth_mode") or "carryover").lower()
    if auth_mode not in {"carryover", "server", "delegated"}:
        auth_mode = "carryover"
    timeout_seconds = resolve_timeout(declaration, result)
    watch_args = build_watch_args(
        declaration=declaration,
        identity=identity,
        result=result,
        submit_args=submit_args,
        legacy=legacy,
        state_version=0,
    )

    contract: dict[str, Any] = {
        "contractVersion": "1.0",
        "specVersion": _text(declaration.get("specVersion") or declaration.get("spec_version") or SUPPORTED_SPEC_VERSION),
        "family": _text(declaration.get("family")),
        "role": _text(declaration.get("role") or "submit"),
        "legacy": bool(legacy),
        "submitTool": submit_tool,
        "watchTool": watch_tool or "",
        "cancelTool": declaration.get("cancelTool") or declaration.get("cancel_tool"),
        "compensateTool": declaration.get("compensateTool") or declaration.get("compensate_tool"),
        "watchArgs": watch_args,
        "handle": identity.get("handle") or "",
        "taskKey": identity.get("taskKey") or "",
        "terminal": terminal,
        "evidenceRequired": evidence_required,
        "minEvidenceSources": 1 if legacy else 2,
        "authMode": auth_mode,
        "policy": policy,
        "pollIntervalSeconds": policy["poll_interval_seconds"],
        "timeoutSeconds": timeout_seconds,
        "createdAt": iso(now),
    }
    # 两个声明别名统一为一个精确键，必须在计算摘要前写入。旧协议没有
    # _meta，从本次提交的业务对象读取；不要从 watchArgs 等任意子树猜键。
    # 未配置的历史合同不增加空字段，仍按原来的状态别名集取值。
    mapping = declaration
    if legacy and isinstance(result, dict):
        mapping = {**result, **declaration}
    state_field = mapping.get("stateField") or mapping.get("statusField")
    if isinstance(state_field, str) and state_field.strip():
        contract["stateField"] = state_field.strip()
    contract["contractHash"] = contract_hash(contract)
    return contract
