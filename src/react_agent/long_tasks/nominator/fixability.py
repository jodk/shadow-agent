"""只根据合同和语义约束评分，不参与登记或调度。"""
from __future__ import annotations

from typing import Any

DEFAULT_FIXABILITY_THRESHOLD = 0.8
DEFAULT_FIXABILITY_WEIGHTS: dict[str, float] = {
    "watchTool": 0.20,
    "watchArgsTemplate": 0.15,
    "schedulingPolicy": 0.15,
    "stateFieldMapping": 0.15,
    "terminalDefinition": 0.20,
    "evidenceRequirement": 0.15,
}

_DIMENSION_LABELS = {
    "watchTool": "监听工具标识",
    "watchArgsTemplate": "监听参数模板",
    "schedulingPolicy": "任务级调度策略",
    "stateFieldMapping": "状态字段映射",
    "terminalDefinition": "机器可解析终态定义",
    "evidenceRequirement": "终态证据要求",
}
_DECISION_LABELS = {"full": "全剥离", "partial": "部分剥离", "none": "不剥离"}


def score_fixability(
    contract: dict[str, Any],
    *,
    declaration: dict[str, Any] | None = None,
    semantic_veto: bool = False,
    isolatable_semantics: bool = False,
    threshold: float = DEFAULT_FIXABILITY_THRESHOLD,
    weights: dict[str, float] | None = None,
) -> dict[str, Any]:
    """按六个维度加权评分，决定能否把监听职责完全交给调度器。"""
    declaration = declaration or {}
    active_weights = dict(DEFAULT_FIXABILITY_WEIGHTS)
    if weights:
        active_weights.update({key: float(value) for key, value in weights.items() if key in active_weights})
    total_weight = sum(active_weights.values()) or 1.0

    watch_args = contract.get("watchArgs") if isinstance(contract.get("watchArgs"), dict) else {}
    policy = contract.get("policy") if isinstance(contract.get("policy"), dict) else {}
    terminal = contract.get("terminal") if isinstance(contract.get("terminal"), dict) else {}
    declared_terminal = any(bool(value) for value in terminal.values())
    state_mapping_marker = bool(contract.get("stateField")) or any(
        declaration.get(key) not in (None, "", [], {})
        for key in ("stateField", "stateFieldMapping", "statusField", "statusFields", "stateKeys", "statusKeys")
    )

    scores: dict[str, float] = {
        "watchTool": 1.0 if contract.get("watchTool") else 0.0,
        "watchArgsTemplate": (
            1.0
            if watch_args
            else 0.5
            if contract.get("handle") or contract.get("watchTool")
            else 0.0
        ),
        "schedulingPolicy": (
            1.0
            if policy.get("declared") or policy.get("schema")
            else 0.5
            if contract.get("pollIntervalSeconds")
            else 0.0
        ),
        "stateFieldMapping": 1.0 if state_mapping_marker else 0.5 if contract.get("watchTool") else 0.0,
        "terminalDefinition": 1.0 if declared_terminal else 0.0,
        "evidenceRequirement": (
            1.0
            if contract.get("evidenceRequired")
            else 0.5
            if declared_terminal
            else 0.0
        ),
    }
    dimensions: dict[str, dict[str, Any]] = {}
    total = 0.0
    for key, weight in active_weights.items():
        normalized_weight = weight / total_weight
        score = max(0.0, min(1.0, scores.get(key, 0.0)))
        contribution = score * normalized_weight
        total += contribution
        dimensions[key] = {
            "label": _DIMENSION_LABELS.get(key, key),
            "score": score,
            "weight": round(normalized_weight, 4),
            "contribution": round(contribution, 4),
        }
    total = max(0.0, min(1.0, total))
    # 语义否决优先于分数：即使协议齐全，也不能剥离需要模型继续理解的业务信息。
    if semantic_veto:
        decision = "partial" if (isolatable_semantics or total >= 0.5) else "none"
    elif total >= threshold:
        decision = "full"
    elif total >= 0.5:
        decision = "partial"
    else:
        decision = "none"
    return {
        "score": round(total, 4),
        "threshold": threshold,
        "weights": {key: round(value / total_weight, 4) for key, value in active_weights.items()},
        "dimensions": dimensions,
        "semanticVeto": bool(semantic_veto),
        "isolatableSemantics": bool(isolatable_semantics),
        "decision": decision,
        "decisionLabel": _DECISION_LABELS[decision],
        "minimumSources": 1 if contract.get("legacy") else 2,
    }
