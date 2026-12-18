"""Harness 扩展层测试。

测试覆盖正常链路和失败链路，全部使用本地假工具，不访问网络。
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List

import pytest

from react_agent.harness import (
    HookManager,
    MiddlewareDecision,
    PluginRegistry,
    PromptComposer,
    PromptSection,
    ToolMiddleware,
    ToolPipeline,
)
from react_agent.tools import Tool, ToolRegistry, ToolResult


@pytest.mark.asyncio
async def test_hook_manager_emit_and_waterfall_keep_registration_order():
    manager = HookManager()
    calls: List[str] = []

    manager.on("event", lambda value: calls.append(f"low:{value}"), priority=1)
    manager.on("event", lambda value: calls.append(f"high:{value}"), priority=10)
    manager.on("change", lambda value: value + 1, priority=1)
    manager.on("change", lambda value: value * 2, priority=0)

    await manager.emit("event", "x")
    result = await manager.waterfall("change", 2)

    assert calls == ["high:x", "low:x"]
    assert result == 6


def test_prompt_composer_orders_templates_conditions_and_scope_overrides():
    composer = PromptComposer(
        [
            PromptSection("late", "late", order=20),
            PromptSection("base", "你好，{{user.name}}", order=10),
            PromptSection("tool", "可使用计算工具", order=15, tools=["calculator"]),
            PromptSection("admin", "管理员规则", order=30, scope="admin"),
        ]
    )
    composer.override("base", "欢迎回来，{{user.name}}")
    composer.append("base", "当前模式：{{mode}}")

    ordinary = composer.compose(
        {"user": {"name": "小明"}, "mode": "test"},
        tools=["calculator"],
    )
    admin = composer.compose(
        {"user": {"name": "小明"}, "mode": "admin"},
        tools=[],
        scope="admin",
    )

    assert ordinary == "欢迎回来，小明\n\n当前模式：test\n\n可使用计算工具\n\nlate"
    assert "管理员规则" in admin
    assert "可使用计算工具" not in admin


@pytest.mark.asyncio
async def test_prompt_composer_supports_async_dynamic_content():
    async def dynamic(context: Dict[str, Any]) -> str:
        return f"动态：{context['value']}"

    composer = PromptComposer([PromptSection("dynamic", dynamic)])
    assert await composer.acompose({"value": 7}) == "动态：7"


def _registry_with_tool(handler):
    registry = ToolRegistry()
    registry.register(
        Tool(
            name="echo",
            description="回显",
            parameters={"type": "object"},
            handler=handler,
        )
    )
    return registry


@pytest.mark.asyncio
async def test_tool_pipeline_integrates_tool_registry_and_replaces_result():
    async def handler(arguments: Dict[str, Any]) -> Dict[str, Any]:
        return {"value": arguments["value"]}

    seen: List[str] = []

    async def pre(context):
        seen.append("pre")
        return {"value": context.arguments["value"] + 1}

    async def post(context, result):
        seen.append("post")
        return ToolResult(ok=True, value={"wrapped": result.value})

    pipeline = ToolPipeline(
        _registry_with_tool(handler),
        [
            ToolMiddleware(
                pre=pre,
                post=post,
            )
        ],
    )
    result = await pipeline.execute("echo", {"value": 1})

    assert result.ok is True
    assert result.value == {"wrapped": {"value": 2}}
    assert seen == ["pre", "post"]


@pytest.mark.asyncio
async def test_tool_pipeline_blocks_without_calling_registry():
    called = False

    async def handler(arguments):
        nonlocal called
        called = True
        return "should not run"

    pipeline = ToolPipeline(
        _registry_with_tool(handler),
        [ToolMiddleware(pre=lambda context: MiddlewareDecision(blocked=True, reason="拒绝执行"))],
    )
    result = await pipeline.execute("echo", {"value": 1})

    assert result == ToolResult(ok=False, error="拒绝执行")
    assert called is False


@pytest.mark.asyncio
async def test_tool_pipeline_retries_timeout_and_returns_failure_after_limit():
    attempts = 0

    async def handler(arguments):
        nonlocal attempts
        attempts += 1
        await asyncio.sleep(0.02)
        return "done"

    pipeline = ToolPipeline(
        _registry_with_tool(handler),
        timeout=0.001,
        retries=2,
    )
    result = await pipeline.execute("echo")

    assert result.ok is False
    assert "TimeoutError" in (result.error or "")
    assert attempts == 3


@pytest.mark.asyncio
async def test_tool_pipeline_uses_middleware_retry_delay_and_avoids_registry_recursion():
    attempts = 0

    async def handler(arguments):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("retry once")
        return arguments["value"]

    pipeline = ToolPipeline(
        middlewares=[
            ToolMiddleware(
                retries=1,
                retry_delay_seconds=0.01,
            )
        ],
    )
    registry = ToolRegistry(pipeline=pipeline)
    registry.register(
        Tool(
            name="echo",
            description="回显",
            parameters={"type": "object"},
            handler=handler,
        )
    )

    started = asyncio.get_running_loop().time()
    result = await registry.execute("echo", {"value": 3})
    elapsed = asyncio.get_running_loop().time() - started

    assert result == ToolResult(ok=True, value=3)
    assert attempts == 2
    assert elapsed >= 0.01


@pytest.mark.asyncio
async def test_tool_pipeline_supports_execute_middleware_and_async_callbacks():
    order: List[str] = []

    async def handler(arguments):
        order.append("tool")
        return arguments["value"]

    async def execute(context, next_call):
        order.append("before")
        value = await next_call()
        order.append("after")
        return ToolResult(ok=True, value=value.value + 1)

    pipeline = ToolPipeline(
        _registry_with_tool(handler),
        [ToolMiddleware(execute=execute)],
    )
    result = await pipeline.execute("echo", {"value": 3})

    assert result.value == 4
    assert order == ["before", "tool", "after"]


@pytest.mark.asyncio
async def test_plugin_registry_installs_only_enabled_extensions():
    composer = PromptComposer()
    hooks = HookManager()
    pipeline = ToolPipeline(
        _registry_with_tool(lambda arguments: "ok"),
    )
    plugin_registry = PluginRegistry()
    plugin_registry.register(
        "disabled",
        prompt=[PromptSection("disabled", "no")],
        mcp=["mcp-disabled"],
        enabled=False,
    )
    plugin_registry.register(
        "enabled",
        prompt=[PromptSection("enabled", "yes")],
        middleware=[ToolMiddleware(name="plugin-middleware")],
        hooks={"ready": lambda: "ready"},
        mcp=["mcp-enabled"],
        skills=["skill-enabled"],
    )

    extensions = plugin_registry.install(
        prompt=composer,
        middleware=pipeline,
        hooks=hooks,
    )

    assert composer.compose() == "yes"
    assert [item.name for item in pipeline.middlewares] == ["plugin-middleware"]
    assert await hooks.emit("ready") == ["ready"]
    assert extensions == {"mcp": ["mcp-enabled"], "skills": ["skill-enabled"]}
    assert plugin_registry.extensions() == extensions
