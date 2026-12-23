from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncIterator

import pytest

from react_agent.chat import ChatService
from react_agent.events import AgentEvent
from react_agent.memory import SQLiteMemory
from react_agent.permissions import ApprovalManager, PermissionMode


class _Tools:
    def set_permission_manager(self, manager: ApprovalManager) -> None:
        self.manager = manager


class _Agent:
    def __init__(self) -> None:
        self.tools = _Tools()
        self.calls: list[list[dict[str, Any]]] = []
        self.entered: list[str] = []
        self.release = asyncio.Event()

    async def stream(
        self,
        messages: list[dict[str, Any]],
        **kwargs: Any,
    ) -> AsyncIterator[AgentEvent]:
        self.calls.append(messages)
        current = messages[-1]["content"]
        self.entered.append(current)
        yield AgentEvent(
            "assistant_completed",
            {"content": f"answer:{current}", "usage": {}},
        )


@pytest.mark.asyncio
async def test_chat_service_keeps_current_message_last_and_owns_persistence(
    tmp_path: Path,
) -> None:
    memory = SQLiteMemory(tmp_path / "memory.db")
    runtime = SimpleNamespace(stream=_Agent().stream)
    agent = runtime.stream.__self__
    service = ChatService(
        memory_provider=lambda: memory,
        runtime_provider=lambda: runtime,
        approval_manager=ApprovalManager(),
    )

    events = [
        event
        async for event in service.stream(
            session_id="chat",
            message="当前问题",
            permission_mode=PermissionMode.FULL_ACCESS,
        )
    ]

    assert events[0].type == "connected"
    assert events[-1].type == "done"
    assert agent.calls[0][-1] == {"role": "user", "content": "当前问题"}
    assert [item["content"] for item in memory.get_messages("chat")] == [
        "当前问题",
        "answer:当前问题",
    ]
    await memory.close()


@pytest.mark.asyncio
async def test_chat_service_serializes_same_session_but_allows_separate_sessions(
    tmp_path: Path,
) -> None:
    memory = SQLiteMemory(tmp_path / "memory.db")
    agent = _Agent()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def stream(
        messages: list[dict[str, Any]],
        **kwargs: Any,
    ) -> AsyncIterator[AgentEvent]:
        agent.calls.append(messages)
        current = messages[-1]["content"]
        entered.set()
        await release.wait()
        yield AgentEvent(
            "assistant_completed",
            {"content": f"answer:{current}", "usage": {}},
        )

    agent.stream = stream  # type: ignore[method-assign]
    service = ChatService(
        memory_provider=lambda: memory,
        runtime_provider=lambda: SimpleNamespace(stream=agent.stream),
        approval_manager=ApprovalManager(),
    )

    first = asyncio.create_task(
        _collect(service.stream(session_id="same", message="one"))
    )
    await entered.wait()
    second = asyncio.create_task(
        _collect(service.stream(session_id="same", message="two"))
    )
    await asyncio.sleep(0)
    assert not second.done()
    release.set()
    await asyncio.gather(first, second)
    assert [call[-1]["content"] for call in agent.calls] == ["one", "two"]
    await memory.close()


@pytest.mark.asyncio
async def test_new_session_does_not_reuse_previous_session_context(
    tmp_path: Path,
) -> None:
    memory = SQLiteMemory(tmp_path / "memory.db")
    memory.append_message(
        "old-session",
        {"role": "user", "content": "上一会话的问题"},
    )
    memory.append_message(
        "old-session",
        {"role": "assistant", "content": "上一会话的答案"},
    )
    agent = _Agent()
    service = ChatService(
        memory_provider=lambda: memory,
        runtime_provider=lambda: SimpleNamespace(stream=agent.stream),
        approval_manager=ApprovalManager(),
    )

    await _collect(service.stream(session_id="new-session", message="当前问题"))

    flattened = str(agent.calls[0])
    assert "上一会话的问题" not in flattened
    assert "上一会话的答案" not in flattened
    assert agent.calls[0][-1] == {"role": "user", "content": "当前问题"}
    await memory.close()


async def _collect(events: AsyncIterator[AgentEvent]) -> list[AgentEvent]:
    return [event async for event in events]
