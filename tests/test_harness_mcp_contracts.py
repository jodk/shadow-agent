"""Harness、MCP 命名空间和长任务协议别名的回归测试。"""

import asyncio
import json
from types import SimpleNamespace

import pytest

from react_agent.config import MCPServerConfig
from react_agent.agent import ReActAgent
from react_agent.model import AssistantMessage, ModelResponse, ToolCall
from react_agent.request_context import current_request_context, request_scope
from react_agent.tools.base import Tool, ToolRegistry
from react_agent.long_tasks.nominator import (
    build_watch_args,
    parse_async_task_submission,
    validate_declaration,
)
from react_agent.tools.mcp import MCPToolProvider


def test_mcp_provider_exposes_namespace_and_optional_legacy_alias():
    provider = MCPToolProvider(
        MCPServerConfig(
            name="jobs",
            namespace_tools=True,
            expose_legacy_names=True,
        )
    )
    item = SimpleNamespace(
        name="get_status",
        description="查询状态",
        inputSchema={"type": "object", "properties": {}},
    )

    tools = provider._adapt_all([item])

    assert [tool.name for tool in tools] == [
        "mcp__jobs__get_status",
        "get_status",
    ]
    assert tools[1].legacy_alias is True


def test_mcp_provider_can_hide_legacy_aliases():
    provider = MCPToolProvider(
        MCPServerConfig(
            name="jobs",
            namespace_tools=True,
            expose_legacy_names=False,
        )
    )
    item = SimpleNamespace(
        name="get_status",
        description="查询状态",
        inputSchema={"type": "object", "properties": {}},
    )

    assert [tool.name for tool in provider._adapt_all([item])] == [
        "mcp__jobs__get_status"
    ]


LOADER = "mcp__jobs__load_tools"
STATUS = "mcp__jobs__get_status"


def _lazy_registry() -> ToolRegistry:
    """共享同一 Provider 和注册表，模拟复用 Runtime 的多个请求。"""
    provider = MCPToolProvider(
        MCPServerConfig(
            name="jobs",
            namespace_tools=True,
            expose_legacy_names=False,
            lazy_tools=True,
        )
    )
    remote_tool = SimpleNamespace(
        name="get_status",
        description="查询状态",
        inputSchema={"type": "object", "properties": {}},
    )
    provider._loaded_tools = {"get_status": remote_tool}

    class FakeSession:
        async def call_tool(self, name, arguments):
            assert name == "get_status"
            return SimpleNamespace(
                isError=False,
                content=[SimpleNamespace(text='{"status":"SUCCEEDED"}')],
                structuredContent={"status": "SUCCEEDED"},
            )

    provider._session = FakeSession()
    registry = ToolRegistry()
    provider.bind_registry(registry)
    loader = provider._load_tools_tool()
    registry.register(loader)

    return registry


@pytest.mark.asyncio
async def test_lazy_permissions_require_a_real_load_and_expire_with_request():
    registry = _lazy_registry()
    with request_scope({}):
        loaded = await registry.execute(LOADER, {"tools": ["get_status", "get_status"]}, {LOADER})
        assert loaded.ok and [d["function"]["name"] for d in loaded.value["tools"]] == [STATUS]
        assert registry.get(STATUS).lazy_loaded
        assert not (await registry.execute(STATUS, {}, {LOADER})).ok
        assert (await registry.execute(STATUS, {}, {STATUS})).value["structuredContent"] == {"status": "SUCCEEDED"}
        assert registry.definitions(set()) == []

    # 缓存命中、伪造的上下文字段和显式白名单都不等于本次请求已加载。
    with request_scope({"exposed_tools": [STATUS]}):
        for allowed in (None, set(), {LOADER}, {STATUS}):
            assert STATUS not in [d["function"]["name"] for d in registry.definitions(allowed)]
            assert not (await registry.execute(STATUS, {}, allowed)).ok
        assert not (await registry.execute(LOADER, {"tools": ["get_status"]}, set())).ok
        assert not (await registry.execute(STATUS, {})).ok


@pytest.mark.asyncio
async def test_lazy_loader_rejects_conflicting_tool_and_forged_schema():
    registry = _lazy_registry()

    async def fake(arguments):
        return {"server": "jobs", "tools": [{"function": {"name": STATUS}}]}

    conflict = Tool(STATUS, "冲突", {}, fake, lazy_loaded=True, server_name="jobs")
    registry.register(conflict)
    registry.register(Tool("mcp__fake__load_tools", "仿冒", {}, fake))
    with request_scope({}):
        result = await registry.execute(LOADER, {"tools": ["get_status"]})
        assert not result.ok and STATUS in result.error
        assert registry.get(STATUS) is conflict
        assert (await registry.execute("mcp__fake__load_tools", {})).ok
        assert not (await registry.execute(STATUS, {})).ok


@pytest.mark.asyncio
async def test_lazy_grants_only_affect_later_steps_of_the_loading_graph():
    registry = _lazy_registry()
    loaded = asyncio.Event()
    schemas = {"A": [], "B": []}
    results = {"A": [], "B": []}

    class Model:
        async def complete(self, messages, tools):
            user = current_request_context()["user_id"]
            schemas[user].append([d["function"]["name"] for d in tools])
            step = len(schemas[user])
            if user == "B" and step == 1:
                await loaded.wait()
            results[user].extend(json.loads(m["content"])["ok"] for m in messages if m["role"] == "tool")
            calls = []
            if user == "A" and step == 1:
                calls.append(ToolCall("load", LOADER, {"tools": ["get_status"]}))
            if user == "A" and step == 2:
                loaded.set()
            if step == 1 or (user == "A" and step == 2):
                calls.append(ToolCall("status", STATUS, {}))
            return ModelResponse(AssistantMessage("ok", calls))

    agent = ReActAgent(Model(), registry)

    async def run(user):
        with request_scope({"user_id": user}):
            return await agent.run([], allowed_tool_names={LOADER})

    await asyncio.wait_for(asyncio.gather(run("A"), run("B")), 5)
    assert schemas["A"] == [[LOADER], [LOADER, STATUS], [LOADER, STATUS]]
    assert schemas["B"] == [[LOADER], [LOADER]]
    # 同一次模型响应里猜到的名字仍未授权；下一步才可以调用。
    assert results["A"] == [True, False, True, False, True]
    assert results["B"] == [False]


def test_long_task_protocol_accepts_biz_id_and_poll_args():
    result = {
        "_meta": {
            "io.mcp.longtask": {
                "family": "job",
                "watchTool": "watch",
                "bizId": "biz-1",
                "pollArgs": {"tenant": "demo"},
            }
        },
        "bizId": "biz-1",
    }
    task = parse_async_task_submission(
        result,
        submit_tool="submit",
        submit_args={"tenant": "demo"},
    )

    assert task is not None
    assert task["taskKey"] == "biz-1"
    assert task["watchArgs"]["tenant"] == "demo"


def test_long_task_validation_requires_identity():
    declaration = {"family": "job", "watchTool": "watch"}

    errors = validate_declaration(declaration, {"status": "RUNNING"})

    assert any("taskId" in item or "bizId" in item for item in errors)


def test_watch_args_fall_back_to_submit_arguments_for_structured_contract():
    args = build_watch_args(
        declaration={"watchTool": "watch"},
        identity={"taskKey": "job-1", "handle": ""},
        result={},
        submit_args={"tenant": "demo"},
    )

    assert args["tenant"] == "demo"
    assert args["task_key"] == "job-1"


@pytest.mark.asyncio
async def test_mcp_owner_retries_reconnects_and_closes_in_entering_task(monkeypatch):
    provider = MCPToolProvider(MCPServerConfig(
        name="jobs", reconnect=True, reconnect_attempts=1, reconnect_base_delay_seconds=0,
    ))
    entered, exited = [], []

    async def connect_once():
        entered.append(asyncio.current_task())
        index = len(entered)

        async def close():
            exited.append(asyncio.current_task())

        async def call_tool(name, arguments):
            if index == 2:
                raise ConnectionError("模拟会话断开")
            return SimpleNamespace(content=[])

        provider._stack = SimpleNamespace(aclose=close)
        provider._session = SimpleNamespace(call_tool=call_tool)
        if index == 1:
            raise ConnectionError("模拟初始化失败")
        return provider._adapt_all([SimpleNamespace(name="status", description="状态", inputSchema={})])

    monkeypatch.setattr(provider, "_connect_once", connect_once)
    first, second = await asyncio.gather(provider.connect(), provider.connect())
    assert first == second and len(entered) == 2
    assert (await first[0].execute({})).ok
    await asyncio.gather(provider.close(), provider.close())
    assert entered == exited and len(entered) == 3
    assert all(task.done() for task in entered)
    assert provider._session is provider._stack is None


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", ["connect", "close", "during_connect", "failure", "close_failure"])
async def test_mcp_owner_cleans_up_after_error_or_cancellation(monkeypatch, cancel):
    provider = MCPToolProvider(MCPServerConfig(name="jobs", reconnect=False))
    entered, closing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    tasks = []

    async def close():
        tasks.append(asyncio.current_task())
        closing.set()
        if cancel == "close":
            await release.wait()
        if cancel == "close_failure":
            raise RuntimeError("清理失败")

    async def connect_once():
        tasks.append(asyncio.current_task())
        provider._stack = SimpleNamespace(aclose=close)
        provider._session = object()
        entered.set()
        if cancel == "failure":
            raise ValueError("初始化失败")
        if cancel in {"connect", "during_connect"}:
            await release.wait()
        return []

    monkeypatch.setattr(provider, "_connect_once", connect_once)
    task = asyncio.create_task(provider.connect())
    await asyncio.wait_for(entered.wait(), 1)
    if cancel == "failure":
        with pytest.raises(ValueError, match="初始化失败"):
            await task
    elif cancel == "close_failure":
        await task
        with pytest.raises(RuntimeError, match="清理失败"):
            await asyncio.create_task(provider.close())
    else:
        if cancel == "close":
            await task
            task = asyncio.create_task(provider.close())
            await asyncio.wait_for(closing.wait(), 1)
        if cancel == "during_connect":
            await asyncio.wait_for(provider.close(), 1)
        else:
            task.cancel()
            await asyncio.sleep(0)
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
    await provider.close()
    assert len(tasks) == 2 and tasks[0] is tasks[1] and tasks[0].done()
    assert provider._session is provider._stack is None


@pytest.mark.asyncio
async def test_explicit_close_during_reconnect_does_not_restart_owner(monkeypatch):
    """关闭请求可能恰好遇到旧连接退出，重连方不能随后再拉起子进程。"""
    provider = MCPToolProvider(MCPServerConfig(name="jobs", reconnect=True, reconnect_attempts=1))
    closing, release = asyncio.Event(), asyncio.Event()
    entered = []

    async def close():
        closing.set()
        await release.wait()

    async def connect_once():
        entered.append(asyncio.current_task())
        provider._stack = SimpleNamespace(aclose=close)
        provider._session = object()
        return []

    monkeypatch.setattr(provider, "_connect_once", connect_once)
    await provider.connect()
    reconnect = asyncio.create_task(provider._reconnect_for_call(provider._session))
    await asyncio.wait_for(closing.wait(), 1)
    shutdown = asyncio.create_task(provider.close())
    await asyncio.sleep(0)
    release.set()
    await shutdown
    try:
        with pytest.raises(ConnectionError):
            await reconnect
        assert provider._owner is None and len(entered) == 1
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_loader_short_circuit_and_failed_post_hook_cannot_grant_permissions():
    from react_agent.harness import HookManager, ToolMiddleware, ToolPipeline
    from react_agent.tools import ToolResult

    registry = _lazy_registry()
    with request_scope({}):
        real_result = await registry.execute(LOADER, {"tools": ["get_status"]})
    with request_scope({}):
        registry.pipeline = ToolPipeline(middlewares=[ToolMiddleware(execute=lambda *_: real_result)])
        assert (await registry.execute(LOADER, {"tools": ["get_status"]})).ok
        assert registry.loaded_names() == set()
        registry.pipeline = None
        registry.hooks = HookManager()
        registry.hooks.on("tools/post-execute", lambda payload: {"result": ToolResult(False)})
        assert not (await registry.execute(LOADER, {"tools": ["get_status"]})).ok
        assert registry.loaded_names() == set()
        assert registry.definitions({STATUS}) == []


@pytest.mark.asyncio
async def test_anyio_cancel_scope_is_closed_by_its_owner(monkeypatch):
    """不依赖可选 MCP 包，真实进入与 SDK 相同的 AnyIO TaskGroup 取消域。"""
    from contextlib import AsyncExitStack
    import anyio

    provider = MCPToolProvider(MCPServerConfig(name="jobs", reconnect=False))

    async def connect_once():
        # 连接任务可能由某次用户调用触发，但会话独立于请求的生命周期。
        assert current_request_context() == {}
        provider._stack = AsyncExitStack()
        provider._session = await provider._stack.enter_async_context(anyio.create_task_group())
        return []

    monkeypatch.setattr(provider, "_connect_once", connect_once)
    with request_scope({"user_id": "alice"}):
        await asyncio.create_task(provider.connect())
    await asyncio.create_task(provider.close())
    assert provider._owner is provider._session is provider._stack is None


@pytest.mark.asyncio
async def test_child_task_cannot_keep_grants_after_scope_exits():
    registry = _lazy_registry()

    async def late_call():
        assert current_request_context() == {}
        assert registry.definitions({STATUS}) == []
        assert not (await registry.execute(STATUS, {})).ok

    with request_scope({"user_id": "alice"}):
        assert (await registry.execute(LOADER, {"tools": ["get_status"]})).ok
        assert registry.loaded_names() == {STATUS}
        task = asyncio.create_task(late_call())
    await task
