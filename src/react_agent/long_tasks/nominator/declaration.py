"""识别 MCP 声明和业务身份，区分自动观察与显式解析的旧协议边界。"""
from __future__ import annotations

from typing import Any

from ..payload import MCP_RESULT_KEYS, decode_structured, find_first, is_mcp_error, iter_nested_dicts

LONGTASK_META_KEY = "io.mcp.longtask"
SUPPORTED_SPEC_VERSION = "1.0"

_WATCH_TOOL_KEYS = (
    "watchTool",
    "watch_tool",
    "monitorTool",
    "monitor_tool",
    "listenerTool",
    "listener_tool",
    "pollTool",
    "poll_tool",
)
_TASK_KEY_KEYS = (
    "task_key",
    "taskKey",
    "taskId",
    "task_id",
    "jobId",
    "job_id",
    "requestId",
    "request_id",
    "bizId",
    "biz_id",
)
_HANDLE_KEYS = ("handle", "task_handle", "taskHandle")


def _text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def field_value(declaration: dict[str, Any], result: Any, keys: tuple[str, ...]) -> Any:
    """按别名优先取声明中的非 None 值，未声明时才查找嵌套响应。"""
    for key in keys:
        value = declaration.get(key)
        if value is not None:
            return value
    return find_first(result, keys) if result is not None else None


def extract_declaration(result: Any) -> dict[str, Any] | None:
    """从结构化结果、扁平键或 JSON 文本中查找新版声明；不推断旧版任务。"""
    for mapping in iter_nested_dicts(result):
        direct = mapping.get(LONGTASK_META_KEY)
        if isinstance(direct, dict):
            return dict(direct)
        flat = mapping.get(f"_meta.{LONGTASK_META_KEY}")
        if isinstance(flat, dict):
            return dict(flat)
        meta = mapping.get("_meta")
        if isinstance(meta, dict):
            value = meta.get(LONGTASK_META_KEY)
            if isinstance(value, dict):
                return dict(value)
    return None


def has_longtask_declaration(result: Any) -> bool:
    """仅判断是否存在新版声明，不代表合同完整或允许登记。"""
    return extract_declaration(result) is not None


def is_valid_longtask_result(result: Any) -> bool:
    """仅认可调用成功且声明完整的新版响应。"""
    if is_mcp_error(decode_structured(result)):
        return False
    declaration = extract_declaration(result)
    return declaration is not None and not validate_declaration(declaration, result)


def parse_watch_tool(declaration: dict[str, Any], result: Any | None = None) -> str | None:
    """优先使用声明中的监听工具名，其次才从响应兼容字段查找。"""
    for key in _WATCH_TOOL_KEYS:
        value = _text(declaration.get(key))
        if value:
            return value
    if result is not None:
        for key in _WATCH_TOOL_KEYS:
            value = find_first(result, (key,))
            if _text(value):
                return _text(value)
    return None


def validate_declaration(declaration: dict[str, Any] | None, result: Any | None = None) -> list[str]:
    """返回缺失字段列表；不完整的显式声明不能降级为单证据旧协议。"""
    if not isinstance(declaration, dict):
        return ["missing io.mcp.longtask declaration"]
    errors: list[str] = []
    if not _text(declaration.get("family")):
        errors.append("declaration.family is required")
    if not parse_watch_tool(declaration, result):
        errors.append("declaration.watchTool is required")
    # 没有业务键或句柄时，调度器无法构造稳定的监听参数和去重键。
    identity = extract_identity(result or {}, declaration)
    if not identity.get("taskKey") and not identity.get("handle"):
        errors.append("declaration.taskId/taskKey/bizId or declaration.handle is required")
    return errors


def _identity_value(declaration: dict[str, Any], result: Any, keys: tuple[str, ...]) -> str:
    for key in keys:
        value = _text(declaration.get(key))
        if value:
            return value
    return _text(find_first(result, keys))


def extract_identity(result: Any, declaration: dict[str, Any] | None = None) -> dict[str, str]:
    """提取业务键和不透明句柄，声明优先；这里不提取任何连接信息。"""
    declaration = declaration or {}
    return {
        "taskKey": _identity_value(declaration, result, _TASK_KEY_KEYS),
        "handle": _identity_value(declaration, result, _HANDLE_KEYS),
    }


def parse_legacy_result(
    result: Any, *, strict: bool
) -> tuple[Any, dict[str, str], str] | None:
    """返回匹配的业务对象、身份和监听工具，自动观察时禁止跨对象拼装。

    显式解析可沿用全部历史别名。自动观察只沿 MCP 返回值和常见业务包装
    向下查找，不将工具描述、连接信息或示例中的字段对视为任务。
    """
    if not strict:
        watch_tool = parse_watch_tool({}, result)
        identity = extract_identity(result)
        if not watch_tool or not identity["taskKey"]:
            return None
        return result, identity, watch_tool

    for item in iter_nested_dicts(result, child_keys=MCP_RESULT_KEYS):
        meta = item.get("_meta")
        if (
            LONGTASK_META_KEY in item
            or f"_meta.{LONGTASK_META_KEY}" in item
            or (isinstance(meta, dict) and LONGTASK_META_KEY in meta)
        ):
            return None
        task_id = item.get("taskId", item.get("task_id"))
        monitor = item.get("monitorTool", item.get("monitor_tool"))
        if (
            isinstance(task_id, (str, int))
            and not isinstance(task_id, bool)
            and _text(task_id)
            and isinstance(monitor, str)
            and monitor.strip()
        ):
            # 已核对的身份不能被同一响应里的 requestId、watchTool 或嵌套 handle 改写。
            return item, {"taskKey": _text(task_id), "handle": ""}, monitor.strip()
    return None
