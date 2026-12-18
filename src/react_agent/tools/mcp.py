"""MCP 工具适配器。

MCP Server 负责暴露工具清单和执行工具。本模块将远端 MCP Tool 转成项目内部的
``Tool``，并把 Agent 侧连接注册信息挂到工具对象上，供长任务观察者捕获
``connCtx``。工具返回体中的 ``_meta`` / ``structuredContent`` 会被完整保留，
因此长任务声明不依赖工具名称。
"""
from __future__ import annotations

import asyncio
import os
import re
from contextvars import Context
from typing import Any, Callable, Dict, List, Tuple

import httpx

from ..config import MCPServerConfig
from .base import Tool

_ENV_PLACEHOLDER = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def mcp_http_client_factory(url: str) -> Callable[..., httpx.AsyncClient]:
    """为指定 MCP 服务构造同源 HTTP 客户端，覆盖 SSE 和流式 HTTP。"""
    origin = httpx.URL(url)

    async def check_origin(request: httpx.Request) -> None:
        # SDK 可能手动跟随 Location，SSE 还会单独下发消息提交地址。
        # 在每次发包前检查，不依赖 HTTP 库仅移除 Authorization 的默认行为。
        target = request.url
        if (target.scheme, target.raw_host, target.port) != (origin.scheme, origin.raw_host, origin.port):
            raise ValueError("拒绝向不同源的 MCP 地址发送请求")

    def create(**kwargs: Any) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            **kwargs, follow_redirects=False, event_hooks={"request": [check_origin]},
        )

    return create


def _expand_value(value: str) -> str:
    return _ENV_PLACEHOLDER.sub(lambda match: os.getenv(match.group(1), ""), str(value))


def _expand_mapping(mapping: Dict[str, str] | None) -> Dict[str, str]:
    return {str(key): _expand_value(value) for key, value in (mapping or {}).items()}


def _extract_env_refs(*mappings: Dict[str, str] | None) -> List[str]:
    names: List[str] = []
    for mapping in mappings:
        for value in (mapping or {}).values():
            for name in _ENV_PLACEHOLDER.findall(str(value)):
                if name not in names:
                    names.append(name)
    return names


def _to_plain(value: Any) -> Any:
    """Convert SDK/Pydantic objects into plain JSON-compatible data."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(key): _to_plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_to_plain(item) for item in value]
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        try:
            return _to_plain(dump(by_alias=True, exclude_none=True, mode="json"))
        except TypeError:
            try:
                return _to_plain(dump(by_alias=True, exclude_none=True))
            except Exception:
                pass
        except Exception:
            pass
    as_dict = getattr(value, "dict", None)
    if callable(as_dict):
        try:
            return _to_plain(as_dict(by_alias=True, exclude_none=True))
        except Exception:
            pass
    return str(value)


def _normalize_transport(raw: str | None) -> str:
    transport = str(raw or "stdio").strip().lower()
    if transport == "streamablehttp":
        transport = "streamable_http"
    return transport


def _extract_meta(response: Any, raw: Any = None) -> Dict[str, Any] | None:
    meta = getattr(response, "_meta", None)
    if meta is None:
        meta = getattr(response, "meta", None)
    if meta is None and isinstance(raw, dict):
        meta = raw.get("_meta") or raw.get("meta")
    if meta is None:
        return None
    plain = _to_plain(meta)
    return plain if isinstance(plain, dict) and plain else None


class MCPToolProvider:
    """Load MCP tools lazily so the core project works without the MCP extra."""

    def __init__(self, config: MCPServerConfig):
        # ``Any`` 表示这里暂时不限制 SDK 对象的具体类型，因为 MCP 是可选依赖。
        self.config = config
        self._session: Any = None
        self._stack: Any = None
        self._owner: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()
        self._connecting = False
        self._connect_lock = asyncio.Lock()
        # 外部关闭使已经排队的连接/重连失效；之后显式 connect() 仍可重新启动。
        self._close_generation = 0
        self._connected_tools: List[Tool] = []
        self.server_instructions: str = ""
        self._loaded_tools: Dict[str, Any] = {}
        self._registry: Any = None
        self._lazy_catalog: Dict[str, Tool] = {}
        self._registration: Dict[str, Any] = self._build_registration()

    def _build_registration(self) -> Dict[str, Any]:
        # 只保存展开后的实际连接参数与引用名；headers/env 不写日志、不返回给 LLM。
        expanded_headers = _expand_mapping(self.config.headers)
        expanded_env = _expand_mapping(self.config.env)
        return {
            "server": self.config.name,
            "transport": _normalize_transport(self.config.transport),
            "url": self.config.url,
            "headers": expanded_headers,
            "env_ref": _extract_env_refs(self.config.headers, self.config.env),
            "env": expanded_env,
            "command": self.config.command,
            "args": list(self.config.args or []),
            "on_behalf_of": self.config.on_behalf_of,
            "scope": list(self.config.scope or []),
            "conn_ctx_ttl_seconds": self.config.conn_ctx_ttl_seconds,
            "auth_mode": self.config.auth_mode,
            "mode": self.config.auth_mode,
        }

    async def _connect_once(self) -> List[Tool]:
        """建立一次连接；失败时由外层统一负责退避和清理。"""
        # 延迟导入：只有用户真的配置 MCP 时才加载可选依赖。
        try:
            from contextlib import AsyncExitStack

            from mcp import ClientSession
        except ImportError as exc:
            raise RuntimeError(
                "MCP support is optional. Install it with: pip install -e '.[mcp]'"
            ) from exc

        transport = _normalize_transport(self.config.transport)
        self._stack = AsyncExitStack()
        if transport == "stdio":
            if not self.config.command:
                raise ValueError("MCP stdio server requires a command.")
            try:
                from mcp import StdioServerParameters
                from mcp.client.stdio import stdio_client
            except ImportError as exc:
                raise RuntimeError(
                    "MCP support is optional. Install it with: pip install -e '.[mcp]'"
                ) from exc
            params_kwargs: Dict[str, Any] = {
                "command": self.config.command,
                "args": list(self.config.args or []),
            }
            if self.config.env:
                params_kwargs["env"] = self._registration["env"]
            read, write = await self._stack.enter_async_context(
                stdio_client(StdioServerParameters(**params_kwargs))
            )
        elif transport in {"streamable_http", "http"}:
            if not self.config.url:
                raise ValueError("MCP streamable_http server requires a url.")
            try:
                from mcp.client.streamable_http import streamable_http_client
            except ImportError as exc:
                raise RuntimeError("请执行 scripts/agent.sh install mcp 更新 MCP SDK") from exc
            # 客户端由连接所属任务托管。退出流式会话后再关闭 HTTP 连接池。
            client = await self._stack.enter_async_context(
                mcp_http_client_factory(self.config.url)(
                    headers=self._registration["headers"], timeout=httpx.Timeout(30, read=300),
                )
            )
            streams = await self._stack.enter_async_context(
                streamable_http_client(self.config.url, http_client=client)
            )
            read, write = streams[0], streams[1]
        elif transport == "sse":
            if not self.config.url:
                raise ValueError("MCP sse server requires a url.")
            try:
                from mcp.client.sse import sse_client
            except ImportError as exc:
                raise RuntimeError(
                    "Installed MCP SDK does not expose sse client"
                ) from exc
            read, write = await self._stack.enter_async_context(
                sse_client(
                    self.config.url, headers=self._registration["headers"],
                    httpx_client_factory=mcp_http_client_factory(self.config.url),
                )
            )
        else:
            raise ValueError(f"Unsupported MCP transport: {self.config.transport}")

        self._session = await self._stack.enter_async_context(ClientSession(read, write))
        initialize_result = await self._session.initialize()
        instructions = getattr(initialize_result, "instructions", None)
        if instructions is None and isinstance(initialize_result, dict):
            instructions = initialize_result.get("instructions")
        self.server_instructions = str(instructions or "").strip()
        response = await self._session.list_tools()
        catalog: Dict[str, Any] = {}
        for item in getattr(response, "tools", None) or []:
            name = str(getattr(item, "name", ""))
            if not name.strip():
                continue
            if name in catalog:
                raise ValueError(f"MCP 工具名重复: {self.config.name}/{name}")
            catalog[name] = item
        self._loaded_tools = catalog
        if self.config.lazy_tools:
            # 延迟模式先只暴露目录加载工具，避免启动时把所有远端 Schema
            # 注入模型上下文；真正的工具目录由这个工具按需返回。
            return [self._load_tools_tool()]
        return self._adapt_all(self._loaded_tools.values())

    async def _own_session(self, ready: asyncio.Future[List[Tool]]) -> None:
        """一个任务持有整个 SDK 生命周期，包括重试前对半开连接的回收。"""
        attempts = max(0, int(self.config.reconnect_attempts)) if self.config.reconnect else 0
        for attempt in range(attempts + 1):
            try:
                self._connecting = True
                if attempt:
                    delay = float(self.config.reconnect_base_delay_seconds) * (2 ** (attempt - 1))
                    await asyncio.sleep(max(0, delay))
                self._connected_tools = await self._connect_once()
                self._connecting = False
                ready.set_result(self._connected_tools)
                await self._stop.wait()
                return
            except (ImportError, ValueError):
                raise
            except Exception:
                if ready.done() or attempt >= attempts:
                    raise
            finally:
                # AnyIO 的取消域必须由进入它的任务退出。此处直接 await，不能对
                # aclose() 单独 create_task 或 shield，否则会切换到另一个任务。
                self._connecting = False
                stack, self._stack = self._stack, None
                self._session = None
                self._connected_tools = []
                if stack is not None:
                    await stack.aclose()
            if self._stop.is_set():
                return

    async def connect(self) -> List[Tool]:
        """并发连接复用同一个会话，等待初始化完成或托管任务失败。"""
        if not self.config.enabled:
            return []
        generation = self._close_generation
        async with self._connect_lock:
            return await self._start_owner(generation)

    async def _start_owner(self, generation: int) -> List[Tool]:
        if self._owner is not None:
            if not self._stop.is_set() and not self._owner.done() and self._session is not None:
                return list(self._connected_tools)
            await self._stop_owner()
        if generation != self._close_generation:
            raise ConnectionError("MCP 连接已关闭")
        self._stop = asyncio.Event()
        self._connecting = True
        ready = asyncio.get_running_loop().create_future()
        # Provider 可跨请求存活。重连也用空上下文启动，避免长期持有用户变量和授权。
        owner = self._owner = Context().run(
            asyncio.create_task, self._own_session(ready), name=f"mcp:{self.config.name}"
        )
        try:
            await asyncio.wait((owner, ready), return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            await self._stop_owner()
            raise
        if owner.done() or self._stop.is_set():
            # 初始化失败时，先让同一任务完成清理，再将原异常交还连接调用方。
            try:
                await asyncio.shield(owner)
            finally:
                if owner.done() and self._owner is owner:
                    self._owner = None
            raise asyncio.CancelledError
        return list(ready.result())

    def _public_name(self, tool_name: str) -> str:
        """生成稳定命名空间，防止不同 MCP Server 的同名工具互相覆盖。"""
        if not self.config.namespace_tools:
            return tool_name
        return f"mcp__{self.config.name}__{tool_name}"

    def _adapt_all(self, tools: Any) -> List[Tool]:
        adapted: List[Tool] = []
        for item in tools:
            original_name = str(item.name)
            primary_name = self._public_name(original_name)
            adapted.append(self._adapt(item, primary_name))
            # 命名空间模式默认仍保留旧名称别名，方便已有 Prompt 和调用方平滑迁移。
            # 别名是否最终注册由工厂在发生名称冲突时决定。
            if (
                self.config.namespace_tools
                and self.config.expose_legacy_names
                and original_name != primary_name
            ):
                adapted.append(self._adapt(item, original_name, legacy_alias=True))
        return adapted

    def _load_tools_tool(self) -> Tool:
        async def handler(arguments: Dict[str, Any]) -> Any:
            names = arguments.get("tools") or arguments.get("names") or []
            if isinstance(names, str):
                names = [names]
            if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
                raise ValueError("tools 必须为工具名列表")
            selected: List[Tool] = []
            for name in dict.fromkeys(names):
                if name not in self._loaded_tools:
                    continue
                public = self._public_name(name)
                tool = self._lazy_catalog.get(public)
                if tool is None:
                    tool = self._adapt(self._loaded_tools[name], public, lazy_loaded=True)
                # 多个请求共享适配对象，但不能把其他 Provider 或静态工具当成自己的。
                existing = self._registry.get(public) if self._registry is not None else None
                if existing is not None and existing is not tool:
                    raise ValueError(f"MCP 工具名冲突: {public}")
                selected.append(tool)
            # 批量预检通过后才写入缓存；检查和注册之间没有 await。
            for tool in selected:
                if self._registry is not None:
                    self._registry.register(tool)
                self._lazy_catalog[tool.name] = tool
            return {
                "server": self.config.name,
                "tools": [tool.openai_definition() for tool in selected],
                "available": sorted(self._loaded_tools),
                "message": "请根据返回的工具 Schema 再发起调用。",
            }

        loader = Tool(
            name=f"mcp__{self.config.name}__load_tools",
            description="按需加载该 MCP Server 的工具 Schema，参数 tools 为工具名列表。",
            parameters={
                "type": "object",
                "properties": {"tools": {"type": "array", "items": {"type": "string"}}},
            },
            handler=handler,
            server_name=self.config.name,
            connection_registration=dict(self._registration),
            always_expose=True,
        )

        loader._lazy_catalog = self._lazy_catalog
        return loader

    def bind_registry(self, registry: Any) -> None:
        """绑定工具注册表，使 lazy_tools 可以在运行时安装真实工具。"""
        self._registry = registry

    def _adapt(
        self,
        mcp_tool: Any,
        public_name: str | None = None,
        *,
        legacy_alias: bool = False,
        lazy_loaded: bool = False,
    ) -> Tool:
        """把 MCP SDK 的工具对象包装成内部 Tool。"""
        # handler 是闭包，会记住当前 mcp_tool 和 self._session，
        # 因此 Agent 只需调用内部统一的 handler。
        async def handler(arguments: Dict[str, Any]) -> Any:
            # ToolRegistry 只看到统一 handler；超时和重连都在这里完成，
            # 因而模型调用链不需要知道 MCP SDK 的连接生命周期。
            last_error: Exception | None = None
            retries = max(0, int(self.config.reconnect_attempts)) if self.config.reconnect else 0
            for attempt in range(retries + 1):
                session = self._session
                try:
                    if session is None:
                        raise ConnectionError("MCP 会话未连接")
                    response = await asyncio.wait_for(
                        session.call_tool(mcp_tool.name, arguments),
                        timeout=float(self.config.call_timeout_seconds),
                    )
                    break
                except Exception as exc:
                    last_error = exc
                    if attempt >= retries:
                        raise
                    await self._reconnect_for_call(session)
            else:  # pragma: no cover - for type checkers
                raise last_error or RuntimeError("MCP call failed")
            content: List[Any] = []
            for item in getattr(response, "content", None) or []:
                if hasattr(item, "text"):
                    content.append(item.text)
                else:
                    content.append(_to_plain(item))
            payload: Dict[str, Any] = {
                "is_error": bool(getattr(response, "isError", False)),
                "content": content,
            }
            structured = getattr(response, "structuredContent", None)
            if structured is not None:
                payload["structuredContent"] = _to_plain(structured)
            meta = _extract_meta(response)
            if meta:
                payload["_meta"] = meta
            return payload

        return Tool(
            name=public_name or self._public_name(str(mcp_tool.name)),
            description=mcp_tool.description or mcp_tool.name,
            parameters=mcp_tool.inputSchema or {"type": "object", "properties": {}},
            handler=handler,
            server_name=self.config.name,
            connection_registration=dict(self._registration),
            always_expose=False,
            legacy_alias=legacy_alias,
            lazy_loaded=lazy_loaded,
        )

    async def _reconnect_for_call(self, failed_session: Any) -> None:
        """同一旧会话上的并发失败只重连一次，避免关闭刚建立的新连接。"""
        async with self._connect_lock:
            if self._stop.is_set():
                raise ConnectionError("MCP 连接已关闭")
            if self._session is failed_session:
                generation = self._close_generation
                await self._stop_owner()
                await self._start_owner(generation)

    async def close(self) -> None:
        """请求托管任务退出。连接中允许打断等待，清理中只等待，禁止重复取消。"""
        self._close_generation += 1
        await self._stop_owner()

    async def _stop_owner(self) -> None:
        owner = self._owner
        if owner is None:
            return
        if not self._stop.is_set():
            self._stop.set()
            if self._connecting:
                owner.cancel()
        try:
            # shield 的对象是已有的 owner。即使关闭调用方被取消，也要等 SDK 收尾。
            try:
                await asyncio.shield(owner)
            except asyncio.CancelledError:
                if not owner.cancelled():
                    await asyncio.shield(asyncio.gather(owner, return_exceptions=True))
                    raise
        finally:
            if owner.done() and self._owner is owner:
                self._owner = None
