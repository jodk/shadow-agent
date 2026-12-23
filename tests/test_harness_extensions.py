"""请求隔离和扩展生命周期回归。模型、工具、Skill 和 SQLite 均为测试替身或临时数据。"""
from __future__ import annotations

import asyncio
from io import StringIO
import json
from pathlib import Path

import pytest

from react_agent.agent import AgentEngine
from react_agent.config import AgentConfig
from react_agent.harness import (
    HookManager, Plugin, PluginRegistry, PromptComposer, PromptSection, ToolMiddleware, ToolPipeline,
)
from react_agent.model import AssistantMessage, ModelResponse, ModelStreamEvent, ToolCall
from react_agent.request_context import current_request_context, request_scope
from react_agent.runtime.capabilities import CapabilityCatalog, CapabilityRouter
from react_agent.skills import SkillLoader
from react_agent.tools import Tool, ToolRegistry
from react_agent.runtime.capabilities import CapabilityHit


@pytest.mark.asyncio
async def test_hook_signature_is_checked_before_side_effects():
    hooks = HookManager()
    seen = []

    def fail(payload=None):
        seen.append(payload)
        raise TypeError("监听器内部错误")

    hooks.on("event", fail)
    with pytest.raises(TypeError, match="监听器内部错误"):
        await hooks.emit("event", 123)
    assert seen == [123]

    async def legacy():
        seen.append("legacy")

    hooks.on("change", lambda data: seen.append(data))
    hooks.on("change", legacy, priority=2)
    hooks.on("change", lambda data: [], priority=2)
    assert await hooks.waterfall("change", [1]) == []
    assert seen == [123, "legacy", []]


@pytest.mark.asyncio
async def test_concurrent_prompt_hooks_and_middleware_share_only_their_own_context():
    hooks, pipeline = HookManager(), ToolPipeline()
    calls = {"甲": [], "乙": []}
    prompt = PromptComposer([PromptSection(
        "request", "{{user_id}}/{{context.session_id}}/{{variables.color}}/{{color}}/{{count}}/{{tool_count}}"
    )])

    def record(event, request):
        user = request["user_id"]
        assert request["variables"]["color"] == user
        calls[user].append(event)
        request["variables"]["color"] = "只改副本"

    for event in ("agent/pre-step", "agent/request", "tools/pre-execute", "tools/post-execute"):
        hooks.on(event, lambda payload, event=event: record(event, payload["context"]))

    async def delta(payload):
        await asyncio.sleep(0)
        record(payload["delta"], payload["context"])

    hooks.on("llm/stream", delta)

    def pre(ctx):
        assert ctx.metadata["user_id"] == ctx.request_context["user_id"]
        record("middleware", ctx.request_context)
        ctx.append_context.append("额外提示")
        ctx.arguments["value"] += 1

    pipeline.register(ToolMiddleware(pre=pre))

    async def echo(arguments):
        assert arguments == {"value": 1}
        await asyncio.sleep(0)
        return current_request_context()["user_id"]

    registry = ToolRegistry([Tool("echo", "回显", {}, echo)], pipeline=pipeline, hooks=hooks)

    class Model:
        async def stream(self, messages, tools):
            user = current_request_context()["user_id"]
            assert messages[0]["content"].endswith(f"{user}/session-{user}/{user}/{user}/0/1")
            if messages[-1]["role"] == "tool":
                result = json.loads(messages[-1]["content"])
                assert result["value"] == user and result["append_context"] == ["额外提示"]
                yield ModelStreamEvent(delta="a")
                yield ModelStreamEvent(delta="b")
                response = AssistantMessage(user, [])
            else:
                response = AssistantMessage("", [ToolCall("id", "echo", {"value": 0})])
            yield ModelStreamEvent(response=ModelResponse(response))

    agent = AgentEngine(Model(), registry, prompt_composer=prompt, hooks=hooks)

    async def run(user):
        variables = {"color": user, "count": 0, "tool_count": 99}
        with request_scope({"user_id": user, "session_id": f"session-{user}", "variables": variables}):
            variables["color"] = "外部已更改"
            return await agent.run([])

    with request_scope({"user_id": "outer"}):
        assert await asyncio.gather(run("甲"), run("乙")) == ["甲", "乙"]
        assert current_request_context() == {"user_id": "outer"}
    assert current_request_context() == {}
    assert calls["甲"] == calls["乙"] == [
        "agent/pre-step", "agent/request", "tools/pre-execute", "middleware", "tools/post-execute",
        "agent/request", "a", "b",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [True, False])
async def test_stream_hook_and_model_finish_before_agent_exits(fail):
    hooks = HookManager()
    started = asyncio.Event()
    finished = []

    async def hook(payload):
        started.set()
        try:
            if fail:
                raise TypeError("流监听失败")
            await asyncio.Event().wait()
        finally:
            finished.append("hook")

    class Model:
        async def stream(self, messages, tools):
            try:
                yield ModelStreamEvent(delta="片段")
            finally:
                finished.append("model")

    hooks.on("llm/stream", hook)
    agent = AgentEngine(Model(), hooks=hooks)
    if fail:
        with pytest.raises(RuntimeError, match="流监听失败"):
            await agent.run([])
    else:
        stream = agent.stream([])
        await stream.__anext__()
        await asyncio.wait_for(started.wait(), 1)
        await stream.aclose()
    assert finished == ["hook", "model"]


@pytest.mark.asyncio
async def test_plugin_lifecycle_preserves_host_extensions_and_replacements():
    prompt = PromptComposer([PromptSection("host", "宿主")])
    pipeline, hooks = ToolPipeline(), HookManager()
    targets = dict(prompt=prompt, middleware=pipeline, hooks=hooks)
    pipeline.register(ToolMiddleware(name="host"))
    hooks.on("ready", lambda: "host")
    plugins = PluginRegistry()
    seen = []

    async def echo(arguments):
        return "ok"

    tool = Tool("echo", "回显", {}, echo)
    plugin = Plugin("test", prompt_sections=[PromptSection("test", "插件")],
                    middlewares=[ToolMiddleware(name="test")], hooks={"ready": [lambda: "plugin"]},
                    tools=[tool], long_task_observers=[lambda *_: seen.append("plugin")])
    plugins.register(plugin)
    plugins.register(plugin)
    extensions = plugins.install(**targets)
    # 复现工厂先收集、后绑定工具注册表的装配顺序。
    registry = ToolRegistry(extensions["tools"], pipeline=pipeline, hooks=hooks)
    registry.add_post_call_observer(lambda *_: seen.append("host"))
    registry.add_post_call_observer(extensions["long_task_observers"][0])
    plugins.install(**targets)
    plugins.reset_installation(**targets)
    assert await hooks.emit("ready") == ["host", "plugin"]
    assert [m.name for m in pipeline.middlewares] == ["host", "test"]
    assert prompt.compose() == "宿主\n\n插件"
    assert (await pipeline.execute("echo")).ok and seen == ["host", "plugin"]
    plugins.disable("test")
    plugins.disable("test")
    assert not (await registry.execute("echo", {})).ok
    assert prompt.compose() == "宿主"
    assert await hooks.emit("ready") == ["host"]
    plugins.enable("test")
    plugins.enable("test")
    assert registry.get("echo") is tool
    replacement = Tool("echo", "宿主接管", {}, echo)
    registry.replace(replacement)
    plugins.uninstall("test")
    plugins.uninstall("test")
    assert [m.name for m in pipeline.middlewares] == ["host"]
    assert registry.get("echo") is replacement
    assert (await registry.execute("echo", {})).ok and seen == ["host", "plugin", "host"]
    assert plugins.names() == []


def test_plugin_conflict_rolls_back_only_added_extensions():
    prompt, pipeline, hooks = PromptComposer(), ToolPipeline(), HookManager()
    plugins = PluginRegistry()
    pipeline.register(ToolMiddleware(name="host"))
    plugins.register("first", prompt=[PromptSection("first", "插件")])
    plugins.register("bad", middleware=[ToolMiddleware(name="host")])
    with pytest.raises(ValueError, match="host"):
        plugins.install(prompt=prompt, middleware=pipeline, hooks=hooks)
    assert prompt.compose() == "" and len(pipeline.middlewares) == 1


@pytest.mark.asyncio
async def test_skill_metadata_scan_stops_at_header_and_respects_invocation_rules(tmp_path, monkeypatch):
    path = tmp_path / "report.md"
    header = ("---\ndescription: 摘要\nwhenToUse: finance\nmetadata: {owner: test}\n"
              "disable-model-invocation: true\n---\n")
    path.write_text(header + "正文内容", encoding="utf-8")

    class HeaderOnly(StringIO):
        def read(self, *args):
            raise AssertionError("扫描时禁止全文读取")

        def readline(self, *args):
            assert self.tell() < len(header), "扫描越过了头部边界"
            return super().readline(*args)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", lambda *a, **kw: HeaderOnly(header + "正文内容"))
        loaded = SkillLoader([tmp_path, path]).load()
        skill, = loaded.skills
        assert skill.name == "report" and skill.metadata == {"owner": "test"}
        tool = Tool("finance", "finance", {}, None, always_expose=True)
        tool.skill_name = skill.name
        skill.tool_names.append(tool.name)
        cache = Tool("cached", "finance", {}, None, lazy_loaded=True)
        registry = ToolRegistry([tool, cache])
        catalog = CapabilityCatalog(tmp_path / "catalog.sqlite", loaded.skills, registry)
        assert "tool:cached" not in catalog.documents
        router = CapabilityRouter(catalog, registry, AgentConfig(always_tools=["cached", "finance"]))
        for query in ("finance", "unrelated"):
            result = await router.route(query)
            assert result.skill_instructions == "" and result.tool_names == []
        skill.user_invocable = False
        assert not (await router.route("/report")).skill_names
    skill.user_invocable = True
    result = await router.route("/report")
    assert result.tool_names == ["finance"] and result.skill_names == ["report"]
    assert "正文内容" in result.skill_instructions and "metadata" not in result.skill_instructions
    assert skill.load_instructions() == "正文内容"


@pytest.mark.asyncio
async def test_capability_router_does_not_treat_unrelated_vector_top_k_as_a_match(
    tmp_path,
):
    """向量库必须通过相关性门槛，不能把 top-k 全部暴露给模型。"""
    loaded = SkillLoader([Path("examples/skills")]).load()
    registry = ToolRegistry(loaded.tools)
    catalog = CapabilityCatalog(tmp_path / "catalog.sqlite", loaded.skills, registry)

    def keyword_search(query: str, limit: int):
        return []

    async def vector_search(query: str, limit: int):
        return [
            CapabilityHit(
                message_id=1,
                capability_id="skill:calculator",
                score=0.394,
                source="capability_vector",
            ),
            CapabilityHit(
                message_id=2,
                capability_id="tool:add_numbers",
                score=0.329,
                source="capability_vector",
            ),
        ]

    catalog.search_keyword = keyword_search
    catalog.search_vector = vector_search
    router = CapabilityRouter(
        catalog,
        registry,
        AgentConfig(
            vector_enabled=True,
            capability_vector_min_score=0.45,
            capability_vector_score_gap=0.10,
        ),
    )

    result = await router.route("出行规划")

    assert result.skill_names == []
    assert result.tool_names == []


@pytest.mark.asyncio
async def test_capability_router_keeps_relevant_skill_tools_after_vector_filter(
    tmp_path,
):
    """相关 Skill 命中后仍可展开其工具，避免只剩 Skill 文档而无法执行。"""
    loaded = SkillLoader([Path("examples/skills")]).load()
    registry = ToolRegistry(loaded.tools)
    catalog = CapabilityCatalog(tmp_path / "catalog.sqlite", loaded.skills, registry)

    catalog.search_keyword = lambda query, limit: []

    async def vector_search(query: str, limit: int):
        return [
            CapabilityHit(
                message_id=1,
                capability_id="skill:calculator",
                score=0.606,
                source="capability_vector",
            ),
            CapabilityHit(
                message_id=2,
                capability_id="tool:add_numbers",
                score=0.438,
                source="capability_vector",
            ),
        ]

    catalog.search_vector = vector_search
    router = CapabilityRouter(
        catalog,
        registry,
        AgentConfig(
            vector_enabled=True,
            capability_vector_min_score=0.45,
            capability_vector_score_gap=0.10,
        ),
    )

    result = await router.route("计算两个数")

    assert result.skill_names == ["calculator"]
    assert result.tool_names == ["add_numbers", "multiply_numbers"]


def test_capability_keyword_search_does_not_match_an_unrelated_single_chinese_character(
    tmp_path,
):
    """中文检索不应因共享一个汉字就命中无关工具。"""
    tool = Tool(
        "calculator",
        "执行精确的数学运算",
        {},
        lambda arguments: 0,
        keywords=["数学", "加法"],
    )
    registry = ToolRegistry([tool])
    catalog = CapabilityCatalog(tmp_path / "catalog.sqlite", [], registry)

    assert catalog.search_keyword("出行规划", 10) == []
