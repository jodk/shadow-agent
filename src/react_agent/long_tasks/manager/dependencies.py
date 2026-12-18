"""热更新兼容性检查。按名字兼容查找工具只用于保护已有任务，不用于处置授权。"""

from __future__ import annotations

from typing import Any, Protocol

from ..store import AsyncTaskStore
from ..task_rules import is_terminal_task


class _Runtime(Protocol):
    """从当前仓库和工具注册表识别热更新依赖。"""

    store: AsyncTaskStore
    _tools: dict[str, Any]


def check_dependencies(runtime: _Runtime, old_config: Any, new_config: Any) -> None:
    """仅在存在未终态 WATCH 时拦截无法证明兼容的配置变更。"""
    pending = [
        task
        for task in runtime.store.list()
        if isinstance(task, dict)
        and str(task.get("kind") or "WATCH").upper() == "WATCH"
        and not is_terminal_task(task)
    ]
    if not pending:
        return

    old_data = _model_dump(old_config)
    new_data = _model_dump(new_config)
    old_long = old_data.get("long_tasks") or old_data.get("longTasks") or {}
    new_long = new_data.get("long_tasks") or new_data.get("longTasks") or {}
    if bool(old_long.get("enabled", False)) != bool(new_long.get("enabled", False)):
        raise ValueError("未终态任务不能在运行中启停长任务调度")
    if str(old_long.get("db_path", old_long.get("dbPath", ""))) != str(
        new_long.get("db_path", new_long.get("dbPath", ""))
    ):
        raise ValueError("未终态任务不能切换任务存储")

    old_harness = old_data.get("harness") or {}
    new_harness = new_data.get("harness") or {}
    for field in ("plugin_modules", "disabled_modules", "enabled_plugins"):
        if list(old_harness.get(field) or []) != list(new_harness.get(field) or []):
            raise ValueError("未终态任务依赖插件，不能在运行中变更插件集合")

    old_servers = _configured_mcp_servers(old_config)
    new_servers = _configured_mcp_servers(new_config)
    referenced_servers: set[str] = set()
    unknown_tool_dependency = False
    for task in pending:
        for tool_name in _task_tool_names(task):
            registration = _tool_registration(runtime._tools, tool_name)
            server = str((registration or {}).get("server") or "").strip()
            if server:
                referenced_servers.add(server)
            else:
                unknown_tool_dependency = True
        conn_ctx = task.get("connCtx")
        if isinstance(conn_ctx, dict):
            server = str(conn_ctx.get("server") or "").strip()
            if server:
                referenced_servers.add(server)

    for server_name in referenced_servers:
        old_server = old_servers.get(server_name)
        new_server = new_servers.get(server_name)
        if old_server is None or new_server is None:
            raise ValueError(f"未终态任务依赖的 MCP 服务已删除或停用: {server_name}")
        if _mcp_route_fingerprint(old_server) != _mcp_route_fingerprint(new_server):
            raise ValueError(f"未终态任务依赖的 MCP 路由或凭据已变化: {server_name}")

    if unknown_tool_dependency:
        old_tools = getattr(old_config, "tools", None)
        new_tools = getattr(new_config, "tools", None)
        old_skills = getattr(old_config, "skills", None)
        new_skills = getattr(new_config, "skills", None)
        if (
            _model_dump(old_tools) != _model_dump(new_tools)
            or _model_dump(old_skills) != _model_dump(new_skills)
        ):
            raise ValueError("未终态任务的工具依赖无法确认，请先完成或取消任务")

    old_wakeup = old_long.get("wakeup") or {}
    if bool(old_wakeup.get("invoke_model", old_wakeup.get("invokeModel", False))) and (
        old_data.get("models") != new_data.get("models")
        or old_data.get("model") != new_data.get("model")
    ):
        raise ValueError("已启用模型唤醒的未终态任务不能切换模型")


def _model_dump(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        result = dump(mode="python")
        return result if isinstance(result, dict) else {}
    return dict(value) if isinstance(value, dict) else {}


def _configured_mcp_servers(config: Any) -> dict[str, Any]:
    """只取主配置中的 MCP 服务，插件服务由插件集合变更保护。"""
    config_data = _model_dump(config)
    tools = config_data.get("tools") or {}
    servers = tools.get("mcp_servers") or tools.get("mcpServers") or []
    result: dict[str, Any] = {}
    for server in servers:
        data = _model_dump(server)
        name = str(data.get("name") or "").strip()
        if name:
            result[name] = data
    return result


def _mcp_route_fingerprint(server: Any) -> tuple[Any, ...]:
    """凭据与路由均属于长任务依赖，切换任一项都需要先处理任务。"""
    data = _model_dump(server)
    return (
        data.get("name"),
        bool(data.get("enabled", True)),
        data.get("transport"),
        data.get("command"),
        tuple(data.get("args") or []),
        data.get("url"),
        tuple(sorted((data.get("headers") or {}).items())),
        tuple(sorted((data.get("env") or {}).items())),
        data.get("on_behalf_of"),
        tuple(data.get("scope") or []),
        data.get("auth_mode"),
    )


def _task_tool_names(task: dict[str, Any]) -> set[str]:
    """收集提交、监听、取消和补偿工具，避免只保护监听工具。"""
    contract = task.get("contract") if isinstance(task.get("contract"), dict) else {}
    names = {
        task.get("submitTool"),
        task.get("watchTool"),
        task.get("monitorTool"),
        task.get("cancelTool"),
        task.get("compensateTool"),
        contract.get("submitTool"),
        contract.get("watchTool"),
        contract.get("cancelTool"),
        contract.get("compensateTool"),
    }
    return {str(name).strip() for name in names if str(name or "").strip()}


def _tool_registration(tools: dict[str, Any], name: str) -> dict[str, Any] | None:
    """从当前注册表读取 MCP 工具路由，兼容对象名和字典键名。"""
    tool = tools.get(name)
    if tool is None:
        for candidate in tools.values():
            if getattr(candidate, "name", None) == name:
                tool = candidate
                break
    registration = getattr(tool, "connection_registration", None)
    return dict(registration) if isinstance(registration, dict) else None
