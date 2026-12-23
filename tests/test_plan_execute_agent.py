from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest

from react_agent.agent import AgentEngine
from react_agent.agent.routing import infer_strategy
from react_agent.model import AssistantMessage, ModelResponse, TokenUsage, ToolCall
from react_agent.tools import Tool, ToolRegistry


def response(content: str | None = None, *, tool_calls: List[ToolCall] | None = None) -> ModelResponse:
    return ModelResponse(
        message=AssistantMessage(content=content, tool_calls=list(tool_calls or [])),
        usage=TokenUsage(prompt_tokens=1, completion_tokens=1),
    )


class ScriptedModel:
    def __init__(self, responses: List[ModelResponse]):
        self.responses = list(responses)
        self.calls: List[Dict[str, Any]] = []

    async def complete(self, messages, tools):
        self.calls.append({"messages": [dict(item) for item in messages], "tools": list(tools)})
        return self.responses.pop(0)


@pytest.mark.asyncio
async def test_plan_and_execute_runs_plan_steps_then_synthesizes_final_answer():
    async def lookup(arguments: Dict[str, Any]) -> str:
        return f"result:{arguments['key']}"

    tools = ToolRegistry(
        [
            Tool(
                name="lookup",
                description="look up a value",
                parameters={"type": "object", "properties": {"key": {"type": "string"}}},
                handler=lookup,
            )
        ]
    )
    model = ScriptedModel(
        [
            response('{"steps":["查找资料","整理结论"]}'),
            response(tool_calls=[ToolCall("call-1", "lookup", {"key": "demo"})]),
            response("资料已找到"),
            response("结论已整理"),
            response("最终答案"),
        ]
    )
    agent = AgentEngine(
        model=model,
        tools=tools,
        max_steps=6,
    )

    events = [
        event
        async for event in agent.stream(
            [{"role": "user", "content": "请先调研资料，再整理结论，最后给出答案。"}]
        )
    ]

    assert events[-1].type == "assistant_completed"
    assert events[-1].data["content"] == "最终答案"
    assert [event.type for event in events].count("plan_created") == 1
    assert [event.type for event in events].count("plan_step_started") == 2
    assert [event.type for event in events].count("plan_step_completed") == 2
    assert [event.type for event in events].count("tool_finished") == 1

    plan = next(event for event in events if event.type == "plan_created")
    assert plan.data["steps"] == ["查找资料", "整理结论"]
    assert model.calls[0]["tools"] == []
    assert model.calls[-1]["tools"] == []
    assert any(
        "当前计划步骤" in item.get("content", "")
        for item in model.calls[1]["messages"]
        if item.get("role") == "user"
    )
    assert json.loads(model.calls[2]["messages"][-1]["content"]) == {
        "ok": True,
        "value": "result:demo",
        "error": None,
    }


@pytest.mark.asyncio
async def test_intent_router_uses_react_for_a_simple_question():
    model = ScriptedModel([response("直接回答")])

    agent = AgentEngine(model=model)

    events = [event async for event in agent.stream([{"role": "user", "content": "hi"}])]

    assert events[-1].type == "assistant_completed"
    assert events[-1].data["content"] == "直接回答"
    assert all(event.type not in {"plan_created", "plan_step_started"} for event in events)


@pytest.mark.asyncio
async def test_intent_router_uses_plan_and_execute_for_a_multi_step_question():
    model = ScriptedModel(
        [
            response('{"steps":["分析问题"]}'),
            response("步骤已完成"),
            response("最终答案"),
        ]
    )

    agent = AgentEngine(model=model)

    events = [
        event
        async for event in agent.stream(
            [{"role": "user", "content": "请先分析问题，再设计实现方案，最后列出执行步骤。"}]
        )
    ]

    assert any(event.type == "plan_created" for event in events)
    assert events[-1].type == "assistant_completed"
    assert events[-1].data["content"] == "最终答案"


def test_strategy_is_inferred_from_user_intent():
    simple = [{"role": "user", "content": "12 乘以 8 是多少？"}]
    complex_task = [
        {
            "role": "user",
            "content": "请先调研三个方案，再比较优缺点，最后给出实施建议和步骤。",
        }
    ]

    assert infer_strategy(simple) == "react"
    assert infer_strategy(complex_task) == "plan-and-execute"


def test_strategy_router_uses_latest_user_message_only():
    messages = [
        {"role": "user", "content": "请调研方案并比较优缺点。"},
        {"role": "assistant", "content": "好的。"},
        {"role": "user", "content": "现在只回答 2 加 2 等于多少。"},
    ]

    assert infer_strategy(messages) == "react"


def test_react_agent_auto_mode_uses_intent_router():
    agent = AgentEngine(model=ScriptedModel([response("answer")]))

    state = agent._build_initial_state(
        [{"role": "user", "content": "请先分析问题，再设计实现方案，最后列出执行步骤。"}],
        "",
        None,
    )

    assert state["strategy"] == "plan-and-execute"


@pytest.mark.parametrize(
    "message",
    [
        "清理磁盘无用的文件",
        "帮我删除无用文件并释放空间",
        "clean up disk files",
    ],
)
def test_router_uses_generic_task_structure_for_operational_requests(message: str):
    # 这些请求通过操作和范围等通用结构进入规划，不依赖磁盘或文件专用路由。
    assert infer_strategy([{"role": "user", "content": message}]) == "plan-and-execute"


def test_router_uses_generic_structure_for_domain_tasks():
    message = "先扫描目标，再筛选候选项，最后执行清理。"

    assert infer_strategy([{"role": "user", "content": message}]) == "plan-and-execute"


def test_agent_has_one_public_entry_point_and_no_fixed_strategy():
    agent = AgentEngine(model=ScriptedModel([response("answer")]))

    assert not hasattr(agent, "strategy")
    with pytest.raises(TypeError):
        AgentEngine(model=ScriptedModel([response("answer")]), strategy="react")
