from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from react_agent.agent import AgentEngine
from react_agent.api import create_app
from react_agent.permissions import ApprovalManager, PermissionMode
from react_agent.request_context import request_scope
from react_agent.tools import Tool, ToolRegistry
from runtime_helpers import runtime_for_engine


class EventCollector:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def emit(self, event_type: str, data: dict[str, Any]) -> None:
        self.events.append((event_type, data))


@pytest.mark.asyncio
async def test_full_access_executes_without_an_approval() -> None:
    calls: list[dict[str, Any]] = []

    async def handler(arguments: dict[str, Any]) -> str:
        calls.append(arguments)
        return "done"

    registry = ToolRegistry(
        [Tool("write_file", "write a file", {}, handler)],
        permission_manager=ApprovalManager(),
    )
    emitter = EventCollector()
    with request_scope(
        {"session_id": "full", "permission_mode": PermissionMode.FULL_ACCESS},
        event_emitter=emitter,
    ):
        result = await registry.execute("write_file", {"path": "a.txt"})

    assert result.ok is True
    assert calls == [{"path": "a.txt"}]
    assert emitter.events == []


@pytest.mark.asyncio
async def test_ask_for_approval_blocks_until_approved_and_executes_once() -> None:
    calls: list[dict[str, Any]] = []

    async def handler(arguments: dict[str, Any]) -> str:
        calls.append(arguments)
        return "done"

    manager = ApprovalManager()
    registry = ToolRegistry(
        [Tool("delete_file", "delete a file", {}, handler)],
        permission_manager=manager,
    )
    emitter = EventCollector()
    with request_scope(
        {
            "session_id": "approval-session",
            "permission_mode": PermissionMode.ASK_FOR_APPROVAL,
        },
        event_emitter=emitter,
    ):
        execution = asyncio.create_task(
            registry.execute("delete_file", {"path": "unused.txt"}, call_id="call-1")
        )
        for _ in range(20):
            if emitter.events:
                break
            await asyncio.sleep(0)

        assert not execution.done()
        assert emitter.events[0][0] == "approval_required"
        approval_id = emitter.events[0][1]["approval_id"]
        assert emitter.events[0][1]["arguments"] == {"path": "unused.txt"}

        resolved = await manager.decide(
            approval_id,
            session_id="approval-session",
            approved=True,
        )
        result = await execution

    assert resolved["status"] == "approved"
    assert result.ok is True
    assert calls == [{"path": "unused.txt"}]
    assert [event[0] for event in emitter.events] == [
        "approval_required",
        "approval_resolved",
    ]


@pytest.mark.asyncio
async def test_rejected_approval_never_enters_tool_handler() -> None:
    calls = 0

    async def handler(arguments: dict[str, Any]) -> str:
        nonlocal calls
        calls += 1
        return "must not run"

    manager = ApprovalManager()
    registry = ToolRegistry(
        [Tool("remove", "remove something", {}, handler)],
        permission_manager=manager,
    )
    emitter = EventCollector()
    with request_scope(
        {"session_id": "reject-session", "permission_mode": "ask_for_approval"},
        event_emitter=emitter,
    ):
        execution = asyncio.create_task(registry.execute("remove", {}))
        while not emitter.events:
            await asyncio.sleep(0)
        approval_id = emitter.events[0][1]["approval_id"]
        await manager.decide(
            approval_id,
            session_id="reject-session",
            approved=False,
        )
        result = await execution

    assert result.ok is False
    assert "rejected" in (result.error or "")
    assert calls == 0


@pytest.mark.asyncio
async def test_approval_is_bound_to_session_and_cannot_be_decided_twice() -> None:
    async def handler(arguments: dict[str, Any]) -> str:
        return "done"

    manager = ApprovalManager()
    registry = ToolRegistry(
        [Tool("mutate", "mutate", {}, handler)],
        permission_manager=manager,
    )
    emitter = EventCollector()
    with request_scope(
        {"session_id": "owner", "permission_mode": PermissionMode.ASK_FOR_APPROVAL},
        event_emitter=emitter,
    ):
        execution = asyncio.create_task(registry.execute("mutate", {}))
        while not emitter.events:
            await asyncio.sleep(0)
        approval_id = emitter.events[0][1]["approval_id"]
        with pytest.raises(KeyError):
            await manager.decide(
                approval_id,
                session_id="other",
                approved=True,
            )
        await manager.decide(approval_id, session_id="owner", approved=True)
        await execution
        with pytest.raises(RuntimeError, match="approved"):
            await manager.decide(approval_id, session_id="owner", approved=True)


def test_permission_mode_is_selected_per_session() -> None:
    from react_agent.chat.service import ChatService

    service = ChatService(
        memory_provider=lambda: None,
        runtime_provider=lambda: None,
        approval_manager=ApprovalManager(),
    )

    assert service.default_permission_mode() is PermissionMode.FULL_ACCESS
    assert service.permission_mode("session") is PermissionMode.FULL_ACCESS
    service.set_permission_mode("session", PermissionMode.ASK_FOR_APPROVAL)
    assert service.permission_mode("session") is PermissionMode.ASK_FOR_APPROVAL


def test_permission_endpoints_are_session_scoped(tmp_path: Path) -> None:
    app = create_app(
        runtime=runtime_for_engine(AgentEngine(object(), ToolRegistry())),
        config_path=tmp_path / "config.yaml",
    )
    with TestClient(app) as client:
        assert client.get("/api/sessions/a/permissions").json() == {
            "permission_mode": "full_access",
            "default": "full_access",
        }
        changed = client.put(
            "/api/sessions/a/permissions",
            json={"permission_mode": "ask_for_approval"},
        )
        assert changed.status_code == 200
        assert client.get("/api/sessions/a/permissions").json() == {
            "permission_mode": "ask_for_approval",
            "default": "full_access",
        }
        assert client.get("/api/sessions/b/permissions").json() == {
            "permission_mode": "full_access",
            "default": "full_access",
        }
        assert (
            client.put(
                "/api/sessions/a/permissions",
                json={"permission_mode": "unsupported"},
            ).status_code
            == 422
        )
