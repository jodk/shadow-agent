"""从监听响应提取终态证据、交叉校验并生成可复算的证明链。

终态锁要求必填字段齐全、独立证据源达到合同门槛且无冲突。新版合同默认
至少两源，旧合同仍支持单源。每一步以固定创世摘要或前一步的摘要为前缀，
串接规范化证据计算散列；模型解读和展示文本不参与散列。
"""
from __future__ import annotations

import math
import re
from datetime import datetime, timezone
from typing import Any

from .payload import canonical_json, decode_structured, find_first, iter_nested_dicts, sha256_hex, unwrap_payload
from .state_equiv import normalize_state

GENESIS_HASH = "0" * 64
EVIDENCE_SOURCE_FIELDS: tuple[str, ...] = (
    "state_field",
    "state_version",
    "result_ref",
    "result_version",
    "result_summary",
    "checksum",
    "output_fields",
    "business_completion",
    "state_event_id",
)

STATUS_KEYS = ("status", "state", "taskStatus", "task_status", "jobStatus", "job_status", "phase")
STATE_VERSION_KEYS = ("state_version", "stateVersion", "state_ver", "stateVer")
RESULT_REF_KEYS = (
    "result_ref",
    "resultRef",
    "artifact_ref",
    "artifactRef",
    "output_ref",
    "outputRef",
    "result_uri",
    "resultUri",
)
RESULT_VERSION_KEYS = ("result_version", "resultVersion", "result_ver", "resultVer")
RESULT_SUMMARY_KEYS = ("result_summary", "resultSummary", "summary", "message", "detail")
CHECKSUM_KEYS = ("checksum", "content_checksum", "contentChecksum", "sha256", "digest", "etag")
OUTPUT_FIELDS_KEYS = ("output_fields", "outputFields", "outputs", "output_keys", "outputKeys")
BUSINESS_COMPLETION_KEYS = (
    "business_completion",
    "businessCompletion",
    "completion_status",
    "completionStatus",
    "business_completed",
    "businessCompleted",
)
STATE_EVENT_ID_KEYS = ("state_event_id", "stateEventId", "event_id", "eventId")
HANDLE_KEYS = ("handle", "task_handle", "taskHandle")
CHECKSUM_CONTENT_KEYS = ("checksum_content", "checksumContent", "checksum_input", "checksumInput", "checksum_payload")
CHECKSUM_EXPECTED_KEYS = ("checksum_expected", "checksumExpected")
RETRY_AFTER_KEYS = ("retry_after", "retryAfter", "next_poll_seconds", "nextPollSeconds", "next_check_seconds")
POLL_INTERVAL_KEYS = ("nextPollIntervalSeconds", "next_poll_interval_seconds")

_HEX_SHA256 = re.compile(r"^[0-9a-fA-F]{64}$")


def _now_iso(now: float | None = None) -> str:
    import time

    now_ts = time.time() if now is None else float(now)
    return datetime.fromtimestamp(now_ts, tz=timezone.utc).isoformat(timespec="milliseconds")


def _present(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, dict, set)):
        return bool(value)
    return True


def _first(payload: Any, keys: tuple[str, ...]) -> Any:
    # 业务对象中的状态优先于传输包装层状态；内层未提供时才回到完整响应。
    inner = unwrap_payload(payload)
    if inner is not payload:
        value = find_first(inner, keys)
        if _present(value):
            return value
    return find_first(payload, keys)


def parse_state_version(value: Any) -> int | str | None:
    """将整数形式统一为 int，保留不透明版本串；布尔值不能冒充版本号。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    text = str(value).strip()
    if not text:
        return None
    if re.fullmatch(r"-?\d+", text):
        try:
            return int(text)
        except ValueError:
            return text
    return text


def _positive_seconds(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return seconds if math.isfinite(seconds) and seconds > 0 else None


def extract_poll_interval(payload: Any) -> float | None:
    """提取任务级持续间隔，不把一次性退避写回任务。"""
    return _positive_seconds(_first(payload, POLL_INTERVAL_KEYS))


def extract_retry_after(payload: Any) -> float | None:
    """本次检查优先采用一次性建议，其次采用新的持续间隔。"""
    return _positive_seconds(_first(payload, RETRY_AFTER_KEYS)) or extract_poll_interval(payload)


def extract_state_version(payload: Any) -> int | str | None:
    """按字段别名提取并解析版本，缺失时不猜测本次进度。"""
    return parse_state_version(_first(payload, STATE_VERSION_KEYS))


def _state_source(payload: Any, contract: dict[str, Any] | None) -> tuple[Any, str | None]:
    """一次选定状态和承载它的业务对象，避免用旁路文本补齐证据。"""
    root = decode_structured(payload)
    contract = contract or {}
    field = contract.get("stateField") or contract.get("statusField")
    keys = STATUS_KEYS
    if isinstance(field, str) and field.strip():
        key = field.strip()
        keys = (key,)
        # status 既可表示传输结果也可表示任务状态。仅屏蔽有内层载荷时
        # 外层的 OK，不能因存在 result 输出而丢掉同层的 SUCCEEDED 等业务词。
        if (
            key == "status"
            and isinstance(root, dict)
            and str(root.get("status")).strip().upper() == "OK"
            and any(k in root for k in ("structuredContent", "structured_content", "data", "result", "content"))
        ):
            root = {k: v for k, v in root.items() if k != "status"}
    inner = unwrap_payload(root)
    for source in (inner, root):
        for item in iter_nested_dicts(source):
            for key in keys:
                if _present(item.get(key)):
                    return item, str(item[key]).strip()
    return inner, None


def extract_status(payload: Any, *, contract: dict[str, Any] | None = None) -> str | None:
    """返回合同指定的业务状态原词，旧合同继续兼容历史别名。"""
    return _state_source(payload, contract)[1]


def extract_evidence(payload: Any, *, contract: dict[str, Any] | None = None) -> dict[str, Any]:
    """收集可复核的证据快照；缺失字段不补默认值，以免误满足合同。"""
    root, status = _state_source(payload, contract)
    evidence: dict[str, Any] = {}

    def put(key: str, value: Any) -> None:
        if _present(value):
            evidence[key] = value

    put("state_field", status)
    put("state_version", parse_state_version(find_first(root, STATE_VERSION_KEYS)))
    put("result_ref", find_first(root, RESULT_REF_KEYS))
    put("result_version", parse_state_version(find_first(root, RESULT_VERSION_KEYS)))
    put("result_summary", find_first(root, RESULT_SUMMARY_KEYS))
    put("checksum", find_first(root, CHECKSUM_KEYS))
    put("output_fields", find_first(root, OUTPUT_FIELDS_KEYS))
    put("business_completion", find_first(root, BUSINESS_COMPLETION_KEYS))
    put("state_event_id", find_first(root, STATE_EVENT_ID_KEYS))
    put("handle", _first(payload, HANDLE_KEYS))
    # 校验原文和期望值只用于比对，不能把同一份校验和重复计为独立证据。
    put("checksum_content", find_first(root, CHECKSUM_CONTENT_KEYS))
    put("checksum_expected", find_first(root, CHECKSUM_EXPECTED_KEYS))
    return evidence


def _normalize_version(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    text = str(value).strip()
    return text or None


def _compute_checksum(content: Any) -> str:
    if isinstance(content, bytes):
        data = content
    elif isinstance(content, str):
        data = content.encode("utf-8")
    else:
        data = canonical_json(content).encode("utf-8")
    import hashlib

    return hashlib.sha256(data).hexdigest()


def validate_terminal_evidence(
    evidence: dict[str, Any] | None,
    *,
    evidence_required: list[str] | tuple[str, ...] | None = None,
    state_version: Any = None,
    result_version: Any = None,
    conflicts: list[dict[str, Any]] | None = None,
    min_sources: int = 2,
    terminal_state: str | None = None,
) -> dict[str, Any]:
    """逐项检查必填字段、独立来源数及冲突，收集全部拒绝原因供恢复诊断。"""
    evidence = dict(evidence or {})
    required = [str(field) for field in (evidence_required or []) if str(field).strip()]
    detected_conflicts: list[dict[str, Any]] = [dict(item) for item in (conflicts or [])]
    # 保留否定原文供审计，但不能把它计作完成证明，其他证据再多也不能锁成功。
    completion = evidence.get("business_completion")
    if completion is False or str(completion).strip().lower() in {"false", "0"}:
        evidence.pop("business_completion")
        state = terminal_state or normalize_state(evidence.get("state_field"))["state"]
        if state == "SUCCEEDED":
            detected_conflicts.append({"type": "business_not_completed"})
    missing = [field for field in required if not _present(evidence.get(field))]
    sources = [field for field in EVIDENCE_SOURCE_FIELDS if _present(evidence.get(field))]

    # 显式传入的版本优先，版本 0 也是有效值；数字与字符串形式统一后再比较。
    sv = state_version if state_version is not None else evidence.get("state_version")
    rv = result_version if result_version is not None else evidence.get("result_version")
    normalized_sv = _normalize_version(sv)
    normalized_rv = _normalize_version(rv)
    if normalized_sv is not None and normalized_rv is not None and normalized_sv != normalized_rv:
        detected_conflicts.append(
            {
                "type": "version_mismatch",
                "state_version": sv,
                "result_version": rv,
            }
        )

    checksum = evidence.get("checksum")
    expected = evidence.get("checksum_expected")
    if _present(checksum) and _present(expected) and str(checksum) != str(expected):
        detected_conflicts.append(
            {"type": "checksum_mismatch", "checksum": checksum, "expected": expected}
        )
    # 只有明确的 SHA-256 十六进制摘要才适合本地复算，不能把任意 ETag 当成它。
    checksum_content = evidence.get("checksum_content")
    if _present(checksum) and _present(checksum_content) and _HEX_SHA256.match(str(checksum)):
        recomputed = _compute_checksum(checksum_content)
        if recomputed.lower() != str(checksum).lower():
            detected_conflicts.append(
                {
                    "type": "checksum_mismatch",
                    "checksum": checksum,
                    "recomputed": recomputed,
                }
            )

    reasons: list[str] = []
    if missing:
        reasons.append("missing required evidence: " + ", ".join(missing))
    if len(sources) < min_sources:
        reasons.append(
            f"insufficient independent evidence sources: {len(sources)} < {min_sources}"
        )
    for conflict in detected_conflicts:
        reasons.append(f"evidence conflict: {conflict.get('type', 'unknown')}")

    ok = not missing and len(sources) >= min_sources and not detected_conflicts
    return {
        "ok": ok,
        "missing": missing,
        "sources": sources,
        "sourceCount": len(sources),
        "conflicts": detected_conflicts,
        "reasons": reasons,
        "minSources": min_sources,
        "required": required,
    }


def _chain_steps(chain: Any) -> list[dict[str, Any]]:
    if isinstance(chain, dict):
        steps = chain.get("steps")
        return [dict(step) for step in steps if isinstance(step, dict)] if isinstance(steps, list) else []
    if isinstance(chain, list):
        return [dict(step) for step in chain if isinstance(step, dict)]
    return []


def build_proof_chain(
    previous_chain: Any,
    evidence: dict[str, Any],
    *,
    timestamp: str | None = None,
) -> dict[str, Any]:
    """在旧步骤副本后追加证据，时间戳仅用于展示，不进入可复算摘要。"""
    steps = _chain_steps(previous_chain)
    prev = str(steps[-1].get("hash") or "") if steps else GENESIS_HASH
    if steps and (not prev or len(prev) != 64):
        # 旧链尾无法作前驱时沿用重建策略，从固定创世摘要开始新链。
        steps = []
        prev = GENESIS_HASH
    digest = sha256_hex(f"{prev}||{canonical_json(evidence)}")
    step = {
        "index": len(steps) + 1,
        "prev": prev,
        "hash": digest,
        "timestamp": timestamp or _now_iso(),
        "evidence": evidence,
    }
    steps.append(step)
    return {
        "genesis": GENESIS_HASH,
        "steps": steps,
        "root": digest,
        "length": len(steps),
    }


def verify_proof_chain(chain: Any) -> bool:
    """从创世摘要逐步复算，校验顺序、前驱、证据摘要以及可选的根与长度。"""
    steps = _chain_steps(chain)
    previous = GENESIS_HASH
    for index, step in enumerate(steps, start=1):
        if step.get("index") != index:
            return False
        if step.get("prev") != previous:
            return False
        evidence = step.get("evidence")
        if not isinstance(evidence, dict):
            return False
        recomputed = sha256_hex(f"{previous}||{canonical_json(evidence)}")
        if recomputed != step.get("hash"):
            return False
        previous = recomputed
    if isinstance(chain, dict):
        root = chain.get("root")
        if root is not None and root != previous:
            return False
        length = chain.get("length")
        if length is not None and length != len(steps):
            return False
    return True


def build_terminal_proof(
    previous_chain: Any,
    evidence: dict[str, Any],
    validation: dict[str, Any],
    *,
    terminal_state: str,
    timestamp: str | None = None,
) -> dict[str, Any]:
    """将终态及验证摘要一同写入证明步骤，原始证据和完整验证结果分别保留。"""
    chain_evidence = {
        **evidence,
        "phase": "terminal",
        "terminalState": terminal_state,
        "validation": {
            "ok": bool(validation.get("ok")),
            "sources": list(validation.get("sources") or []),
            "sourceCount": int(validation.get("sourceCount") or 0),
        },
    }
    chain = build_proof_chain(previous_chain, chain_evidence, timestamp=timestamp)
    return {
        "chain": chain,
        "root": chain["root"],
        "evidence": evidence,
        "validation": validation,
        "terminalState": terminal_state,
    }


__all__ = [
    "EVIDENCE_SOURCE_FIELDS",
    "GENESIS_HASH",
    "build_proof_chain",
    "build_terminal_proof",
    "extract_evidence",
    "extract_poll_interval",
    "extract_retry_after",
    "extract_state_version",
    "extract_status",
    "parse_state_version",
    "validate_terminal_evidence",
    "verify_proof_chain",
]
