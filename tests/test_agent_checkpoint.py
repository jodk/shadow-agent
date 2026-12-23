from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Dict, List

import pytest

from react_agent.agent import AgentEngine
from react_agent.agent.checkpoint import AgentCheckpointStore
from react_agent.model import AssistantMessage, ModelResponse, TokenUsage


def answer(content: str) -> ModelResponse:
    return ModelResponse(
        message=AssistantMessage(content=content, tool_calls=[]),
        usage=TokenUsage(prompt_tokens=1, completion_tokens=1),
    )


class ScriptedModel:
    def __init__(self, content: str) -> None:
        self.content = content

    async def complete(self, messages: List[Dict[str, Any]], tools: List[Dict[str, Any]]):
        return answer(self.content)


class BlockingModel:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def complete(self, messages: List[Dict[str, Any]], tools: List[Dict[str, Any]]):
        self.started.set()
        await self.release.wait()
        return answer("不应在中断前完成")


@pytest.mark.asyncio
async def test_react_checkpoint_survives_engine_rebuild_and_resumes(tmp_path: Path):
    store = AgentCheckpointStore(tmp_path / "checkpoints.db")
    saver = await store.start()
    first_model = BlockingModel()
    first = AgentEngine(model=first_model, checkpointer=saver)
    owner = {
        "user_id": "u1",
        "session_id": "s1",
        "conversation_id": "s1",
    }

    stream = first.stream(
        [{"role": "user", "content": "请回答这个问题"}],
        checkpoint_owner=owner,
    )
    events = []
    async for event in stream:
        events.append(event)
        if event.type == "model_started":
            break
    checkpoint = next(event for event in events if event.type == "checkpoint")
    await stream.aclose()
    await store.close()

    restarted_store = AgentCheckpointStore(tmp_path / "checkpoints.db")
    restarted_saver = await restarted_store.start()
    resumed = AgentEngine(
        model=ScriptedModel("断点续跑成功"),
        checkpointer=restarted_saver,
    )
    resumed_events = [
        event
        async for event in resumed.stream(
            [{"role": "user", "content": "resume"}],
            checkpoint_thread_id=checkpoint.data["thread_id"],
            checkpoint_resume=True,
            checkpoint_owner=owner,
        )
    ]

    assert resumed_events[-1].type == "assistant_completed"
    assert resumed_events[-1].data["content"] == "断点续跑成功"
    assert any(
        event.type == "checkpoint"
        and event.data["resumed"] is True
        for event in resumed_events
    )
    await restarted_store.close()


@pytest.mark.asyncio
async def test_react_and_plan_graphs_persist_completed_state(tmp_path: Path):
    store = AgentCheckpointStore(tmp_path / "checkpoints.db")
    saver = await store.start()

    react = AgentEngine(model=ScriptedModel("react"), checkpointer=saver)
    react_events = [
        event
        async for event in react.stream(
            [{"role": "user", "content": "hi"}],
            checkpoint_thread_id="react-run",
        )
    ]
    assert react_events[-1].type == "assistant_completed"

    plan = AgentEngine(model=ScriptedModel('{"steps":["完成"]}'), checkpointer=saver)
    plan_events = [
        event
        async for event in plan.stream(
            [{"role": "user", "content": "请先分析，再给方案"}],
            checkpoint_thread_id="plan-run",
        )
    ]
    assert plan_events[-1].type == "assistant_completed"

    react_state = await react.react_graph.aget_state(
        {"configurable": {"thread_id": "react-run"}}
    )
    plan_state = await plan.plan_graph.aget_state(
        {"configurable": {"thread_id": "plan-run"}}
    )
    assert react_state.values["status"] == "completed"
    assert plan_state.values["status"] == "completed"
    assert plan_state.values["strategy"] == "plan-and-execute"
    await store.close()
