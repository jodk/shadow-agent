"""根据本轮用户意图选择 Agent 执行策略。"""

from __future__ import annotations

import re
from typing import Any, Dict, List


REACT_STRATEGY = "react"
PLAN_AND_EXECUTE_STRATEGY = "plan-and-execute"

# 这些词描述任务结构，而不是某个业务领域。
_PLAN_KEYWORDS = (
    "调研",
    "研究",
    "比较",
    "对比",
    "优缺点",
    "方案",
    "规划",
    "计划",
    "实施",
    "分阶段",
    "工作流",
    "执行计划",
    "综合",
    "research",
    "compare",
    "comparison",
    "evaluate options",
    "implementation plan",
    "step-by-step",
    "workflow",
    "multi-step",
)

# 面向操作的通用表达。它们只说明用户希望系统完成一项工作，不能单独
# 因为“磁盘”“文件”或其他领域名词触发规划。
_ACTION_MARKERS = (
    "请",
    "帮我",
    "执行",
    "处理",
    "完成",
    "实现",
    "修改",
    "创建",
    "删除",
    "清理",
    "整理",
    "配置",
    "部署",
    "修复",
    "排查",
    "生成",
    "迁移",
    "更新",
    "安装",
    "导入",
    "导出",
    "搜索",
    "查找",
    "筛选",
    "评估",
    "验证",
    "检查",
    "准备",
    "设置",
    "do ",
    "make ",
    "create ",
    "delete ",
    "clean ",
    "organize ",
    "configure ",
    "deploy ",
    "fix ",
    "generate ",
    "migrate ",
    "update ",
    "install ",
    "search ",
    "filter ",
    "check ",
    "set up ",
)

# 这些词表达范围、筛选条件或结果约束。与操作表达同时出现时，通常需要
# 先理解范围，再执行动作，因此属于通用的多阶段结构信号。
_SCOPE_MARKERS = (
    "所有",
    "无用",
    "重复",
    "过期",
    "相关",
    "合适",
    "符合",
    "目标",
    "候选",
    "指定",
    "需要",
    "不需要",
    "unused",
    "duplicate",
    "outdated",
    "relevant",
    "suitable",
    "matching",
    "target",
    "candidate",
    "selected",
)

# 连接词组合比单个词更能说明用户明确要求多个连续阶段。
_MULTI_STEP_PATTERNS = (
    re.compile(r"先.{0,80}(?:再|然后|接着)"),
    re.compile(r"先.{0,80}(?:再|然后|接着).{0,80}(?:最后|并且|再)"),
    re.compile(r"(?:首先|第一步).{0,80}(?:其次|第二步).{0,80}(?:最后|第三步)"),
    re.compile(r"\b(?:first|then|next).{0,120}\b(?:finally|lastly)\b", re.I),
)
_NUMBERED_STEP_PATTERN = re.compile(r"(?:^|\n)\s*(?:\d+[\.\、\)]|[-*])\s+\S+")


def _latest_user_content(messages: List[Dict[str, Any]]) -> str:
    """取最近一条用户消息，避免历史任务影响当前问题的模式选择。"""
    for message in reversed(messages):
        if message.get("role") != "user":
            continue
        content = message.get("content", "")
        if isinstance(content, str):
            return content.strip()
        if isinstance(content, list):
            parts = [
                item.get("text", "")
                for item in content
                if isinstance(item, dict) and isinstance(item.get("text"), str)
            ]
            return " ".join(parts).strip()
        return str(content).strip()
    return ""


def infer_strategy(
    messages: List[Dict[str, Any]],
) -> str:
    """根据用户意图返回 ``react`` 或 ``plan-and-execute``。

    模式只由最近一条用户消息决定。Agent 和应用配置都不提供固定模式入口，
    因为同一个会话中可以连续出现简单问答和复杂执行任务。
    """

    content = _latest_user_content(messages)
    lowered = content.lower()
    if any(keyword in content or keyword in lowered for keyword in _PLAN_KEYWORDS):
        return PLAN_AND_EXECUTE_STRATEGY
    if any(pattern.search(content) for pattern in _MULTI_STEP_PATTERNS):
        return PLAN_AND_EXECUTE_STRATEGY
    if len(_NUMBERED_STEP_PATTERN.findall(content)) >= 2:
        return PLAN_AND_EXECUTE_STRATEGY
    has_action = any(marker in content or marker in lowered for marker in _ACTION_MARKERS)
    has_scope = any(marker in content or marker in lowered for marker in _SCOPE_MARKERS)
    # 操作 + 范围/筛选条件意味着任务需要先界定对象，再执行动作。这个判断
    # 不依赖具体对象名，因此同样适用于文件、数据、代码、配置和其他领域。
    if has_action and has_scope:
        return PLAN_AND_EXECUTE_STRATEGY
    # 英文祈使句通常缺少中文连接词。较长的操作请求默认进入规划路径，
    # 短命令仍保持低延迟的 ReAct 路径。
    if has_action and len(content.split()) >= 3 and any(
        marker in lowered for marker in ("clean ", "organize ", "configure ", "deploy ", "migrate ")
    ):
        return PLAN_AND_EXECUTE_STRATEGY
    return REACT_STRATEGY
