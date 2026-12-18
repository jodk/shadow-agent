"""确定性调度器的 MCP 调用边界，不依赖 Agent 对话循环。

有连接上下文时只使用提交时捕获的路由，不从工具返回、环境变量或其他
工具注册推断替代服务。仅在本次调用的内存副本中解封请求头。
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from .conn_ctx import (
    ConnCtxSealError,
    conn_ctx_expired,
    decode_conn_ctx,
    redact_conn_ctx,
    redact_url,
)
from .payload import is_mcp_error, to_plain_data

logger = logging.getLogger(__name__)

DEFAULT_MCP_CALL_TIMEOUT_SECONDS = 60.0
_HTTP_TRANSPORTS = {"http", "streamable_http", "streamable-http"}


class MCPCallError(RuntimeError):
    """向调度器报告错误码、是否可重试和脱敏后的诊断信息。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.details = dict(details or {})

    def to_dict(self) -> dict[str, Any]:
        """转换成调度器可持久化的结构，不包含底层异常对象。"""
        return {
            "type": "mcp_call_error",
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
            "details": self.details,
        }


def _sanitize_error_text(text: Any, headers: dict[str, Any] | None) -> str:
    if isinstance(text, BaseException):
        return type(text).__name__
    value = str(text or "")
    for header_value in (headers or {}).values():
        secret = str(header_value or "")
        if len(secret) >= 4:
            value = value.replace(secret, "***")
    if len(value) > 500:
        value = value[:497] + "..."
    return value


def _normalize_transport(raw_transport: Any) -> str:
    transport = str(raw_transport or "").strip().lower()
    if transport == "streamablehttp":
        transport = "streamable_http"
    if transport in _HTTP_TRANSPORTS:
        return "streamable_http"
    return transport


def _build_connection(conn_ctx: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """按传输类型构建独立调用参数，HTTP 头与 stdio 进程环境不能混用。"""
    transport = _normalize_transport(conn_ctx.get("transport") or "streamable_http")
    if transport not in {"streamable_http", "sse", "stdio"}:
        raise MCPCallError(
            "unsupported_transport",
            f"unsupported MCP transport in conn_ctx: {transport or 'empty'}",
            retryable=False,
        )
    headers = conn_ctx.get("headers")
    headers = dict(headers) if isinstance(headers, dict) else {}
    on_behalf_of = conn_ctx.get("on_behalf_of")
    if on_behalf_of and "on_behalf_of" not in headers:
        headers["on_behalf_of"] = str(on_behalf_of)

    if transport in {"streamable_http", "sse"}:
        url = conn_ctx.get("url")
        if not isinstance(url, str) or not url.strip():
            raise MCPCallError(
                "invalid_conn_ctx",
                "conn_ctx.url is required for HTTP/SSE transports",
                retryable=False,
                details={"transport": transport, "url": redact_url(url)},
            )
        connection: dict[str, Any] = {
            "transport": transport,
            "url": url.strip(),
        }
        if headers:
            connection["headers"] = headers
    else:
        command = conn_ctx.get("command")
        if not isinstance(command, str) or not command.strip():
            raise MCPCallError(
                "invalid_conn_ctx",
                "conn_ctx.command is required for stdio transport",
                retryable=False,
                details={"transport": "stdio"},
            )
        connection = {
            "transport": "stdio",
            "command": command.strip(),
            "args": list(conn_ctx.get("args") or []),
        }
        if isinstance(conn_ctx.get("env"), dict):
            connection["env"] = dict(conn_ctx["env"])
    return transport, connection


def _tool_name_candidates(tool_name: str, server_name: str) -> list[str]:
    """同一服务器内优先匹配原名，再兼容命名空间与旧版前缀。"""
    name = str(tool_name or "").strip()
    candidates: list[str] = []
    if name:
        candidates.append(name)
    namespace = f"mcp__{server_name}__"
    if server_name and name.startswith(namespace):
        candidates.append(name[len(namespace) :])
    if server_name and name.startswith(f"{server_name}_"):
        candidates.append(name[len(server_name) + 1 :])
    if server_name and not name.startswith(f"{server_name}_"):
        candidates.append(f"{server_name}_{name}")
    result: list[str] = []
    for candidate in candidates:
        if candidate and candidate not in result:
            result.append(candidate)
    return result


def _mcp_response_to_payload(response: Any) -> dict[str, Any]:
    """与提交端对齐 MCP 返回结构，同时保留调用错误标记和结构化业务数据。"""
    content: list[Any] = []
    for item in getattr(response, "content", None) or []:
        text = getattr(item, "text", None)
        content.append(text if text is not None else to_plain_data(item))
    payload: dict[str, Any] = {
        "is_error": bool(
            getattr(response, "isError", getattr(response, "is_error", False))
        ),
        "content": content,
    }
    structured = getattr(response, "structuredContent", None)
    if structured is None:
        structured = getattr(response, "structured_content", None)
    if structured is not None:
        payload["structuredContent"] = to_plain_data(structured)
    meta = getattr(response, "_meta", None)
    if meta is None:
        meta = getattr(response, "meta", None)
    if meta is not None:
        plain_meta = to_plain_data(meta)
        if isinstance(plain_meta, dict) and plain_meta:
            payload["_meta"] = plain_meta
    return payload


def _select_tool_name(tool_name: str, server_name: str, names: list[str]) -> str | None:
    for candidate in _tool_name_candidates(tool_name, server_name):
        if candidate in names:
            return candidate
    suffix = f"_{tool_name}"
    for name in names:
        if name == tool_name or name.endswith(suffix):
            return name
    return None


async def _invoke_with_mcp_sdk(
    tool_name: str,
    arguments: dict[str, Any],
    conn_ctx: dict[str, Any],
    *,
    timeout_seconds: float,
    exact: bool = False,
) -> dict[str, Any]:
    """在同一超时窗口内建立会话、核对工具目录并调用，退出时逆序释放资源。"""
    from contextlib import AsyncExitStack

    from mcp import ClientSession

    transport, connection = _build_connection(conn_ctx)
    server_name = str(conn_ctx.get("server") or "async-task-server")

    async def _run() -> Any:
        async with AsyncExitStack() as stack:
            if transport == "stdio":
                from mcp import StdioServerParameters
                from mcp.client.stdio import stdio_client

                params = StdioServerParameters(
                    command=connection["command"],
                    args=list(connection.get("args") or []),
                    **(
                        {"env": dict(connection["env"])}
                        if isinstance(connection.get("env"), dict)
                        else {}
                    ),
                )
                read, write = await stack.enter_async_context(stdio_client(params))
            elif transport == "sse":
                from mcp.client.sse import sse_client

                read, write = await stack.enter_async_context(
                    sse_client(
                        connection["url"],
                        headers=connection.get("headers") or None,
                    )
                )
            else:
                try:
                    from mcp.client.streamable_http import streamablehttp_client
                except ImportError:
                    from mcp.client.streamable_http import (
                        streamable_http_client as streamablehttp_client,
                    )

                streams = await stack.enter_async_context(
                    streamablehttp_client(
                        connection["url"],
                        headers=connection.get("headers") or None,
                    )
                )
                read, write = streams[0], streams[1]

            session = await stack.enter_async_context(ClientSession(read, write))
            await session.initialize()
            listed = await session.list_tools()
            names = [
                str(getattr(tool, "name", ""))
                for tool in getattr(listed, "tools", None) or []
            ]
            # 有副作用的调用只接受已授权的原名，禁止后缀模糊匹配。
            if exact:
                selected = tool_name if names.count(tool_name) == 1 else None
            else:
                selected = _select_tool_name(tool_name, server_name, names)
            if selected is None:
                raise MCPCallError(
                    "tool_not_found",
                    f"MCP watch tool not found: {tool_name}",
                    retryable=False,
                    details={
                        "server": server_name,
                        "availableTools": sorted(names)[:50],
                    },
                )
            response = await session.call_tool(selected, dict(arguments or {}))
            return _mcp_response_to_payload(response)

    return await asyncio.wait_for(
        _run(), timeout=max(1.0, float(timeout_seconds))
    )


async def _invoke_from_conn_ctx(
    tool_name: str,
    arguments: dict[str, Any],
    conn_ctx: dict[str, Any],
    *,
    timeout_seconds: float,
) -> Any:
    # 优先使用项目声明的 MCP SDK。只有导入不可用才尝试兼容适配器，
    # 连接失败、授权失败等不能被误判为缺少依赖并再次派发。
    try:
        return await _invoke_with_mcp_sdk(
            tool_name,
            arguments,
            conn_ctx,
            timeout_seconds=timeout_seconds,
        )
    except ImportError:
        logger.debug(
            "mcp SDK unavailable; trying langchain-mcp-adapters fallback"
        )

    try:
        from langchain_mcp_adapters.client import MultiServerMCPClient
    except Exception as exc:  # pragma: no cover - optional runtime dependency
        raise MCPCallError(
            "mcp_adapter_unavailable",
            f"MCP adapter unavailable: {type(exc).__name__}",
            retryable=False,
        ) from exc

    _transport, connection = _build_connection(conn_ctx)
    server_name = str(conn_ctx.get("server") or "async-task-server")

    try:
        client = MultiServerMCPClient(
            {server_name: connection},
            tool_name_prefix=False,
        )
    except TypeError:
        # 兼容尚无 tool_name_prefix 参数的旧版适配器。
        client = MultiServerMCPClient({server_name: connection})

    async def _run() -> Any:
        tools = await client.get_tools(server_name=server_name)
        by_name = {str(getattr(tool, "name", "")): tool for tool in tools}
        selected_name = _select_tool_name(tool_name, server_name, list(by_name))
        selected = by_name.get(selected_name) if selected_name else None
        if selected is None:
            raise MCPCallError(
                "tool_not_found",
                f"MCP watch tool not found: {tool_name}",
                retryable=False,
                details={"server": server_name, "availableTools": sorted(by_name)[:50]},
            )
        if hasattr(selected, "ainvoke"):
            return await selected.ainvoke(dict(arguments or {}))
        if hasattr(selected, "invoke"):
            return await asyncio.to_thread(selected.invoke, dict(arguments or {}))
        raise MCPCallError(
            "tool_not_invocable",
            f"MCP tool is not invocable: {tool_name}",
            retryable=False,
        )

    try:
        return await asyncio.wait_for(_run(), timeout=max(1.0, float(timeout_seconds)))
    finally:
        close = getattr(client, "aclose", None) or getattr(client, "close", None)
        if callable(close):
            try:
                result = close()
                if asyncio.iscoroutine(result):
                    await result
            except Exception:
                logger.debug("Ignoring MCP client close error", exc_info=True)


async def _invoke_fallback_tool(tool: Any, args: dict[str, Any], timeout: float) -> Any:
    """旧任务只能调用宿主明确注入的后备工具，兼容同步和异步接口。"""
    if hasattr(tool, "ainvoke"):
        return await asyncio.wait_for(tool.ainvoke(args), timeout=timeout)
    # 项目本地 Tool.execute 返回 ToolResult，失败时不能把 value 当作监听证据。
    if hasattr(tool, "execute"):
        outcome = await asyncio.wait_for(tool.execute(args), timeout=timeout)
        value = getattr(outcome, "value", outcome)
        ok = getattr(outcome, "ok", True)
        if ok is False:
            raise MCPCallError(
                "mcp_call_failed",
                "fallback tool failed",
                retryable=True,
            )
        return value
    return await asyncio.wait_for(asyncio.to_thread(tool.invoke, args), timeout=timeout)


def _checked_payload(result: Any) -> Any:
    """传输成功仍可能是 MCP 工具失败，错误正文不得进入终态证据或日志。"""
    payload = to_plain_data(result)
    if is_mcp_error(payload):
        raise MCPCallError("mcp_call_failed", "MCP tool reported an error", retryable=True)
    return payload


async def call_mcp_tool(
    tool_name: str,
    arguments: dict[str, Any] | None,
    *,
    conn_ctx: dict[str, Any] | None = None,
    timeout_seconds: float | None = None,
    fallback_tools: dict[str, Any] | None = None,
    exact: bool = False,
) -> Any:
    """按捕获的连接调用工具，返回业务数据，失败则抛出结构化错误。

    密封校验失败或授权过期需要重新授权，不能切换到后备工具绕过。只有
    无连接上下文的历史任务才走 ``fallback_tools``，两条路径共用错误检查。
    """
    timeout = float(timeout_seconds or DEFAULT_MCP_CALL_TIMEOUT_SECONDS)
    args = dict(arguments or {})
    if isinstance(conn_ctx, dict) and conn_ctx:
        try:
            decoded = decode_conn_ctx(conn_ctx)
        except ConnCtxSealError as exc:
            raise MCPCallError(
                "credential_error",
                str(exc),
                retryable=False,
                details={"connCtx": redact_conn_ctx(conn_ctx)},
            ) from exc
        if not isinstance(decoded, dict):
            raise MCPCallError(
                "invalid_conn_ctx", "conn_ctx is not an object", retryable=False
            )
        if conn_ctx_expired(decoded):
            raise MCPCallError(
                "conn_ctx_expired",
                "captured connection context has expired; re-authorization is required",
                retryable=False,
                details={"connCtx": redact_conn_ctx(decoded)},
            )
        headers = decoded.get("headers") if isinstance(decoded.get("headers"), dict) else None
        try:
            # 严格模式不切换适配器，避免已派发后异常导致二次调用。
            invoke = _invoke_with_mcp_sdk if exact else _invoke_from_conn_ctx
            result = await invoke(
                tool_name,
                args,
                decoded,
                timeout_seconds=timeout,
                **({"exact": True} if exact else {}),
            )
        except asyncio.TimeoutError as exc:
            raise MCPCallError(
                "timeout",
                f"MCP call timed out after {timeout:g}s",
                retryable=True,
                details={"tool": tool_name, "connCtx": redact_conn_ctx(decoded)},
            ) from exc
        except MCPCallError:
            raise
        except Exception as exc:
            safe_text = _sanitize_error_text(exc, headers)
            raise MCPCallError(
                "mcp_call_failed",
                f"MCP call failed: {safe_text or type(exc).__name__}",
                retryable=True,
                details={
                    "tool": tool_name,
                    "exceptionType": type(exc).__name__,
                    "connCtx": redact_conn_ctx(decoded),
                },
            ) from exc
        return _checked_payload(result)

    if fallback_tools is not None and not exact:
        tool = fallback_tools.get(tool_name)
        if tool is None:
            raise MCPCallError(
                "tool_not_found",
                f"MCP tool not found: {tool_name}",
                retryable=False,
            )
        try:
            result = await _invoke_fallback_tool(tool, args, timeout)
        except asyncio.TimeoutError as exc:
            raise MCPCallError(
                "timeout",
                f"MCP call timed out after {timeout:g}s",
                retryable=True,
                details={"tool": tool_name},
            ) from exc
        except MCPCallError:
            raise
        except Exception as exc:
            raise MCPCallError(
                "mcp_call_failed",
                f"MCP call failed: {_sanitize_error_text(exc, None) or type(exc).__name__}",
                retryable=True,
                details={"tool": tool_name, "exceptionType": type(exc).__name__},
            ) from exc
        return _checked_payload(result)

    raise MCPCallError(
        "conn_ctx_missing",
        "conn_ctx is required to route the scheduled MCP call",
        retryable=False,
        details={"tool": tool_name},
    )


__all__ = [
    "DEFAULT_MCP_CALL_TIMEOUT_SECONDS",
    "MCPCallError",
    "call_mcp_tool",
]
