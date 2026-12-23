"""LangGraph 核心 Agent 的行为与拓扑测试。

这些测试只使用本地假模型和假工具，不访问网络，用来锁定重构后的公共
事件契约、消息格式、usage 累加和 LangGraph 条件分支行为。
"""
from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, List

import pytest

from react_agent.agent import AgentEngine
from react_agent.agent.graph import (
    ROUTE_CALL_MODEL,
    ROUTE_COMPLETE,
    ROUTE_END,
    ROUTE_EXECUTE_TOOLS,
    ROUTE_LIMIT_REACHED,
    ROUTE_NEXT_PLAN_STEP,
    ROUTE_SYNTHESIZE,
    route_after_model,
    route_after_plan_model,
    route_after_tools,
)
from react_agent.events import AgentEvent
from react_agent.model import (
    AssistantMessage,
    ModelResponse,
    ModelStreamEvent,
    TokenUsage,
    ToolCall,
)
from react_agent.tools import Tool, ToolRegistry


def _response(
    content: str | None = None,
    *,
    tool_calls: List[ToolCall] | None = None,
    prompt_tokens: int = 10,
    completion_tokens: int = 5,
    estimated: bool = False,
) -> ModelResponse:
    return ModelResponse(
        message=AssistantMessage(content=content, tool_calls=list(tool_calls or [])),
        usage=TokenUsage(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
            estimated=estimated,
        ),
    )


class ScriptedStreamModel:
    """按脚本依次返回响应，并支持为每个响应配置流式文本片段。"""

    def __init__(
        self,
        responses: List[Any],
        deltas: List[List[str]] | None = None,
    ):
        self.responses = list(responses)
        self.deltas = list(deltas or [])
        self.calls: List[Dict[str, Any]] = []

    async def stream(self, messages: List[Dict[str, Any]], tools: List[Dict[str, Any]]):
        # 保存快照，避免后续节点继续 append conversation 影响断言。
        self.calls.append(
            {
                "messages": [dict(item) for item in messages],
                "tools": [dict(item) for item in tools],
            }
        )
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        chunks = self.deltas.pop(0) if self.deltas else []
        for chunk in chunks:
            yield ModelStreamEvent(delta=chunk)
        yield ModelStreamEvent(response=item)


class CompleteOnlyModel:
    """不实现 stream() 的简单模型，用来验证降级兼容路径。"""

    def __init__(self, responses: List[Any]):
        self.responses = list(responses)
        self.calls: List[Dict[str, Any]] = []

    async def complete(self, messages: List[Dict[str, Any]], tools: List[Dict[str, Any]]):
        self.calls.append(
            {
                "messages": [dict(item) for item in messages],
                "tools": [dict(item) for item in tools],
            }
        )
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _register_echo(registry: ToolRegistry) -> None:
    async def handler(arguments: Dict[str, Any]) -> Dict[str, Any]:
        return {"echo": arguments.get("text", "")}

    registry.register(
        Tool(
            name="echo",
            description="Echo input text",
            parameters={
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
            },
            handler=handler,
        )
    )


async def _collect(agent: AgentEngine, messages, **kwargs) -> List[AgentEvent]:
    return [event async for event in agent.stream(messages, **kwargs)]


async def test_agent_runs_without_tools_and_emits_stream_events():
    registry = ToolRegistry()
    _register_echo(registry)
    model = ScriptedStreamModel(
        [_response("hello", prompt_tokens=12, completion_tokens=3)],
        deltas=[["he", "llo"]],
    )
    agent = AgentEngine(
        model=model,
        tools=registry,
        system_prompt="You are a test assistant.",
        max_steps=3,
    )

    events = await _collect(
        agent,
        [{"role": "user", "content": "hi"}],
        additional_instructions="只有当问题涉及计算时才参考计算 Skill。",
    )

    assert [event.type for event in events] == [
        "model_started",
        "assistant_delta",
        "assistant_delta",
        "model_usage",
        "assistant_completed",
    ]
    assert [event.data["content"] for event in events if event.type == "assistant_delta"] == [
        "he",
        "llo",
    ]
    assert events[-1].data["content"] == "hello"
    assert events[-1].data["usage"] == {
        "prompt_tokens": 12,
        "completion_tokens": 3,
        "total_tokens": 15,
        "estimated": False,
    }

    # prepare 节点把 Skill 说明追加进 system 提示词，并只暴露允许的工具。
    sent_messages = model.calls[0]["messages"]
    assert sent_messages[0]["role"] == "system"
    assert "You are a test assistant." in sent_messages[0]["content"]
    assert "计算 Skill" in sent_messages[0]["content"]
    assert sent_messages[1] == {"role": "user", "content": "hi"}
    assert [tool["function"]["name"] for tool in model.calls[0]["tools"]] == ["echo"]


async def test_agent_executes_tool_and_returns_tool_result_to_model():
    registry = ToolRegistry()
    _register_echo(registry)
    call = ToolCall(id="call-1", name="echo", arguments={"text": "ping"})
    model = ScriptedStreamModel(
        [
            _response(tool_calls=[call], prompt_tokens=10, completion_tokens=2),
            _response("done", prompt_tokens=20, completion_tokens=4),
        ]
    )
    agent = AgentEngine(model=model, tools=registry, max_steps=4)

    events = await _collect(agent, [{"role": "user", "content": "echo ping"}])

    assert [event.type for event in events] == [
        "model_started",
        "model_usage",
        "tool_started",
        "tool_finished",
        "model_started",
        "model_usage",
        "assistant_completed",
    ]
    tool_finished = next(event for event in events if event.type == "tool_finished")
    assert tool_finished.data == {
        "id": "call-1",
        "name": "echo",
        "ok": True,
        "value": {"echo": "ping"},
        "error": None,
    }

    # 第二次模型调用必须能看到 assistant.tool_calls 与对应 tool 消息。
    second_messages = model.calls[1]["messages"]
    assert [item["role"] for item in second_messages] == [
        "system",
        "user",
        "assistant",
        "tool",
    ]
    assistant = second_messages[2]
    assert assistant["tool_calls"][0]["id"] == "call-1"
    assert assistant["tool_calls"][0]["type"] == "function"
    assert json.loads(assistant["tool_calls"][0]["function"]["arguments"]) == {
        "text": "ping"
    }
    tool_message = second_messages[3]
    assert tool_message["tool_call_id"] == "call-1"
    assert json.loads(tool_message["content"]) == {
        "ok": True,
        "value": {"echo": "ping"},
        "error": None,
    }


async def test_agent_executes_multiple_tool_calls_in_order():
    registry = ToolRegistry()
    _register_echo(registry)
    first = ToolCall(id="call-1", name="echo", arguments={"text": "first"})
    second = ToolCall(id="call-2", name="echo", arguments={"text": "second"})
    model = ScriptedStreamModel(
        [
            _response(tool_calls=[first, second]),
            _response("both done"),
        ]
    )
    agent = AgentEngine(model=model, tools=registry, max_steps=3)

    events = await _collect(agent, [{"role": "user", "content": "two"}])
    tool_events = [
        (event.type, event.data.get("id"))
        for event in events
        if event.type in {"tool_started", "tool_finished"}
    ]
    assert tool_events == [
        ("tool_started", "call-1"),
        ("tool_finished", "call-1"),
        ("tool_started", "call-2"),
        ("tool_finished", "call-2"),
    ]
    tool_messages = [
        item for item in model.calls[1]["messages"] if item["role"] == "tool"
    ]
    assert [item["tool_call_id"] for item in tool_messages] == ["call-1", "call-2"]
    assert events[-1].data["content"] == "both done"


async def test_agent_emits_error_event_when_model_fails():
    model = CompleteOnlyModel([RuntimeError("boom"), RuntimeError("boom")])
    agent = AgentEngine(model=model, tools=ToolRegistry(), max_steps=3)

    events = await _collect(agent, [{"role": "user", "content": "hi"}])
    assert [event.type for event in events] == ["model_started", "error"]
    assert events[-1].data["message"] == "RuntimeError: boom"

    # run() 在错误事件出现时抛出 RuntimeError。
    with pytest.raises(RuntimeError, match="RuntimeError: boom"):
        await agent.run([{"role": "user", "content": "hi"}])


async def test_agent_stops_at_max_steps_after_executing_last_tools():
    registry = ToolRegistry()
    calls: List[Dict[str, Any]] = []

    async def handler(arguments: Dict[str, Any]) -> str:
        calls.append(arguments)
        return "ok"

    registry.register(
        Tool(
            name="work",
            description="work",
            parameters={"type": "object", "properties": {}},
            handler=handler,
        )
    )
    loop_call = ToolCall(id="call-loop", name="work", arguments={"n": 1})
    model = ScriptedStreamModel(
        [
            _response(tool_calls=[loop_call]),
            _response(tool_calls=[loop_call]),
            # 第三次响应不会被消费：第二次工具执行后已触发 max_steps。
            _response("should not happen"),
        ]
    )
    agent = AgentEngine(model=model, tools=registry, max_steps=2)

    events = await _collect(agent, [{"role": "user", "content": "loop"}])
    assert len(model.calls) == 2
    assert len(calls) == 2
    assert events[-1].type == "error"
    assert events[-1].data["message"] == "Maximum agent steps reached (2)."
    assert [event.type for event in events].count("assistant_completed") == 0


async def test_allowed_tool_names_filters_schema_and_blocks_unexposed_call():
    registry = ToolRegistry()
    _register_echo(registry)

    async def dangerous(arguments: Dict[str, Any]) -> str:
        return "should not run"

    registry.register(
        Tool(
            name="secret",
            description="secret tool",
            parameters={"type": "object", "properties": {}},
            handler=dangerous,
        )
    )
    secret_call = ToolCall(id="call-secret", name="secret", arguments={})
    model = ScriptedStreamModel(
        [
            _response(tool_calls=[secret_call]),
            _response("handled"),
        ]
    )
    agent = AgentEngine(model=model, tools=registry, max_steps=3)

    events = await _collect(
        agent,
        [{"role": "user", "content": "secret"}],
        allowed_tool_names={"echo"},
    )

    assert [tool["function"]["name"] for tool in model.calls[0]["tools"]] == ["echo"]
    tool_finished = next(event for event in events if event.type == "tool_finished")
    assert tool_finished.data["ok"] is False
    assert "not exposed" in tool_finished.data["error"]
    assert events[-1].type == "assistant_completed"

    # 显式传空集合表示不暴露任何工具，而不是回退到全部工具。
    empty_model = ScriptedStreamModel([_response("no tools")])
    empty_agent = AgentEngine(model=empty_model, tools=registry, max_steps=2)
    await _collect(
        empty_agent,
        [{"role": "user", "content": "none"}],
        allowed_tool_names=set(),
    )
    assert empty_model.calls[0]["tools"] == []


async def test_complete_only_model_works_without_stream_method():
    model = CompleteOnlyModel([_response("plain answer")])
    agent = AgentEngine(model=model, tools=ToolRegistry(), max_steps=2)

    answer = await agent.run([{"role": "user", "content": "hi"}])
    assert answer == "plain answer"


async def test_usage_is_accumulated_across_model_steps():
    registry = ToolRegistry()
    _register_echo(registry)
    call = ToolCall(id="call-1", name="echo", arguments={"text": "x"})
    model = ScriptedStreamModel(
        [
            _response(tool_calls=[call], prompt_tokens=10, completion_tokens=2),
            _response("ok", prompt_tokens=20, completion_tokens=7, estimated=True),
        ]
    )
    agent = AgentEngine(model=model, tools=registry, max_steps=3)

    events = await _collect(agent, [{"role": "user", "content": "hi"}])
    usage_events = [event for event in events if event.type == "model_usage"]
    assert [event.data["total_tokens"] for event in usage_events] == [12, 27]
    completed = next(event for event in events if event.type == "assistant_completed")
    assert completed.data["usage"] == {
        "prompt_tokens": 30,
        "completion_tokens": 9,
        "total_tokens": 39,
        "estimated": True,
    }


async def test_graph_topology_and_conditional_routes():
    agent = AgentEngine(
        model=CompleteOnlyModel([]),
        tools=ToolRegistry(),
        max_steps=3,
    )
    graph = agent.react_graph.get_graph()
    assert {
        "prepare",
        "call_model",
        "execute_tools",
        "complete",
        "limit_reached",
    } <= set(graph.nodes)

    # 纯函数路由可以直接单测，不需要运行整张图。
    assert route_after_model({"status": "failed", "error": "x"}) == ROUTE_END
    assert route_after_model({"pending_tool_calls": [{"id": "1"}]}) == ROUTE_EXECUTE_TOOLS
    assert route_after_model({"pending_tool_calls": []}) == ROUTE_COMPLETE
    assert route_after_plan_model(
        {"plan": ["one", "two"], "plan_index": 0, "planning_phase": "executing"}
    ) == ROUTE_NEXT_PLAN_STEP
    assert route_after_plan_model(
        {"plan": ["one"], "plan_index": 0, "planning_phase": "executing"}
    ) == ROUTE_SYNTHESIZE
    assert route_after_plan_model(
        {
            "plan": ["one", "two"],
            "plan_index": 0,
            "step": 2,
            "max_steps": 2,
            "planning_phase": "executing",
        }
    ) == ROUTE_LIMIT_REACHED
    assert route_after_plan_model({"planning_phase": "synthesizing"}) == ROUTE_COMPLETE
    assert route_after_tools({"step": 1, "max_steps": 3}) == ROUTE_CALL_MODEL
    assert route_after_tools({"step": 3, "max_steps": 3}) == ROUTE_LIMIT_REACHED


async def test_assistant_delta_is_streamed_before_model_finishes():
    """验证事件桥确实实时转发增量，而不是等整张图结束后一次性返回。"""

    stream_started = asyncio.Event()
    release_model = asyncio.Event()

    class BlockingModel:
        def __init__(self):
            self.calls = 0

        async def stream(self, messages, tools):
            self.calls += 1
            yield ModelStreamEvent(delta="partial")
            stream_started.set()
            # 模型在发出第一个 delta 后挂起，测试需要在此时就读到增量事件。
            await release_model.wait()
            yield ModelStreamEvent(response=_response("partial"))

    agent = AgentEngine(model=BlockingModel(), tools=ToolRegistry(), max_steps=2)
    stream = agent.stream([{"role": "user", "content": "hi"}])

    first = await asyncio.wait_for(stream.__anext__(), timeout=1)
    second = await asyncio.wait_for(stream.__anext__(), timeout=1)
    assert first.type == "model_started"
    assert second.type == "assistant_delta"
    assert second.data == {"content": "partial", "step": 1}
    assert stream_started.is_set()
    assert not release_model.is_set()

    release_model.set()
    rest: List[AgentEvent] = []
    while True:
        try:
            rest.append(await asyncio.wait_for(stream.__anext__(), timeout=1))
        except StopAsyncIteration:
            break
    assert [event.type for event in rest] == [
        "model_usage",
        "assistant_completed",
    ]
    assert rest[-1].data["content"] == "partial"
