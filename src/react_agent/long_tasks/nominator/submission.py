"""解析提交响应，捕获宿主连接并组装 WATCH 候选；不执行外部调用。"""
from __future__ import annotations

import json
import time
from typing import Any
from uuid import uuid4

from .. import state_equiv
from ..conn_ctx import build_conn_ctx, redact_conn_ctx
from ..payload import decode_structured, is_mcp_error, sha256_hex
from ..task_rules import contract_hash, iso
from .contract import build_contract
from .declaration import (
    extract_declaration,
    extract_identity,
    parse_legacy_result,
    validate_declaration,
)
from .fixability import DEFAULT_FIXABILITY_THRESHOLD, score_fixability


def _dedup_key(contract: dict[str, Any]) -> str:
    if contract["legacy"]:
        # 旧键使用默认 JSON 分隔符（含空格）；必须对序列化后的文本直接散列。
        payload = json.dumps(
            {
                "taskId": contract["taskKey"],
                "monitorTool": contract["watchTool"],
                "submitTool": contract["submitTool"],
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        return sha256_hex(payload)

    parts = {
        "kind": "WATCH",
        "family": contract["family"],
        "taskKey": contract["taskKey"],
        "handle": contract["handle"],
        "submitTool": contract["submitTool"],
        "watchTool": contract["watchTool"],
    }
    return sha256_hex({key: value for key, value in parts.items() if value})


def _build_task(
    contract: dict[str, Any],
    *,
    fixability: dict[str, Any],
    conn_ctx: dict[str, Any] | None,
    now: float | None,
) -> dict[str, Any]:
    dedup_key = _dedup_key(contract)
    now_ts = time.time() if now is None else float(now)
    terminal = contract["terminal"]
    terminal_states = sorted({
        *state_equiv.TERMINAL_STATES,
        *terminal["success"],
        *terminal["failure"],
        *terminal["canceled"],
    })
    first_delay = float(contract["policy"]["first_delay"])
    task: dict[str, Any] = {
        "kind": "WATCH",
        "id": uuid4().hex,
        "dedupKey": dedup_key,
        "family": contract["family"],
        "taskKey": contract["taskKey"],
        "handle": contract["handle"],
        "taskId": contract["taskKey"] or contract["handle"],
        "submitTool": contract["submitTool"],
        "watchTool": contract["watchTool"],
        "monitorTool": contract["watchTool"],
        "watchArgs": dict(contract["watchArgs"]),
        "monitorArgs": dict(contract["watchArgs"]),
        "contract": contract,
        "connCtx": conn_ctx,
        "stateVersion": 0,
        "lastNormalizedState": None,
        "state": "PENDING",
        "schedulerState": "PENDING",
        "pollIntervalSeconds": contract["pollIntervalSeconds"],
        "timeoutSeconds": contract["timeoutSeconds"],
        "terminal": terminal,
        "terminalStates": terminal_states,
        "evidenceRequired": list(contract["evidenceRequired"]),
        "retryCount": 0,
        "nextCheckAt": now_ts + first_delay,
        "lastCheckedAt": None,
        "lastStatus": None,
        "lastResult": None,
        "lastError": None,
        "evidence": None,
        "proofChain": None,
        "executionToken": {
            "state": "HELD_LLM",
            "version": 1,
            "holder": "llm",
            "leaseUntil": 0,
            "updatedAt": iso(now),
        },
        "terminalLockedAt": None,
        "terminalState": None,
        "terminalNotifiedAt": None,
        "wakeupKey": None,
        "wakeupTaskId": None,
        "wakeupState": None,
        "createdAt": iso(now),
        "updatedAt": iso(now),
        "fixability": fixability,
        "specVersion": contract["specVersion"],
    }
    if not contract["legacy"]:
        task["authMode"] = contract["authMode"]
    return task


def parse_submission(
    result: Any,
    *,
    submit_tool: str,
    submit_args: Any = None,
    conn_ctx: dict[str, Any] | None = None,
    on_behalf_of: str | None = None,
    now: float | None = None,
    semantic_veto: bool = False,
    isolatable_semantics: bool = False,
    fixability_threshold: float = DEFAULT_FIXABILITY_THRESHOLD,
    conn_ctx_ttl_seconds: float | None = None,
    strict_legacy: bool = False,
) -> dict[str, Any] | None:
    """校验提交结果，生成候选任务；不满足条件时返回 None，不触发登记。

    ``strict_legacy`` 用于自动观察所有工具；显式调用解析器仍支持历史别名。
    无论哪种入口都先检查 MCP 错误标记，再判断声明，最后才兼容旧协议。
    """
    result = decode_structured(result)
    if is_mcp_error(result):
        return None
    declaration = extract_declaration(result)
    legacy = declaration is None
    if declaration is None:
        match = parse_legacy_result(result, strict=strict_legacy)
        if match is None:
            return None
        result, identity, watch_tool = match
        # 旧终态和策略由合同从匹配到的业务对象读取，不从外层响应补字段。
        declaration = {"family": "", "watchTool": watch_tool}
    else:
        if validate_declaration(declaration, result):
            return None
        identity = extract_identity(result, declaration)

    contract = build_contract(
        declaration=declaration,
        result=result,
        submit_tool=submit_tool,
        submit_args=submit_args,
        identity=identity,
        legacy=legacy,
        now=now,
    )
    if not legacy:
        # build_watch_args 已补齐身份和版本。仅新版在提名时丢弃空值。
        contract["watchArgs"] = {
            key: value for key, value in contract["watchArgs"].items() if value not in (None, "")
        }
    fixability = score_fixability(
        contract,
        declaration=declaration,
        semantic_veto=semantic_veto,
        isolatable_semantics=isolatable_semantics,
        threshold=fixability_threshold,
    )
    encoded_conn_ctx = build_conn_ctx(
        conn_ctx,
        called_tool=submit_tool,
        on_behalf_of=on_behalf_of,
        mode=contract["authMode"],
        now=now,
        ttl_seconds=conn_ctx_ttl_seconds,
    )
    contract["connCtxSummary"] = redact_conn_ctx(encoded_conn_ctx)
    contract["contractHash"] = contract_hash(contract)
    return _build_task(contract, fixability=fixability, conn_ctx=encoded_conn_ctx, now=now)


# 保留历史入口名称，两种调用共用同一套校验和合同构建逻辑。
parse_async_task_submission = parse_submission
