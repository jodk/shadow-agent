"""长任务补偿的契约、连接授权、去重和审计专项测试。"""
from __future__ import annotations

import asyncio

import pytest

from react_agent.long_tasks.manager import AsyncMCPTaskManager
from react_agent.long_tasks.payload import sha256_hex
from react_agent.long_tasks.store import SQLiteTaskStore


def _contract(**overrides):
    contract = {
        "specVersion": "1.0",
        "family": "jobs",
        "watchTool": "watch_job",
        "cancelTool": "cancel_job",
        "compensateTool": "compensate_job",
        "connCtxSummary": {"server": "jobs"},
    }
    contract.update(overrides)
    contract["contractHash"] = sha256_hex(
        {key: value for key, value in contract.items() if key != "contractHash"}
    )
    return contract


def _task(task_id: str = "task-1", **overrides):
    task = {
        "kind": "WATCH",
        "id": task_id,
        "userId": "user-1",
        "conversationId": "conversation-1",
        "state": "FAILED",
        "schedulerState": "DONE",
        "terminalState": "FAILED",
        "terminalLockedAt": "2026-12-18T00:00:00+00:00",
        "handle": "handle-1",
        "taskKey": "task-key-1",
        "contract": _contract(),
        "connCtx": {
            "captured_by": "agent",
            "server": "jobs",
            "transport": "streamable_http",
            "url": "https://jobs.example/mcp",
            "headers": {"X-Access-Key": "secret-value"},
            "scope": ["compensate:compensate_job"],
            "expires_at": 4102444800,
        },
    }
    task.update(overrides)
    return task


class _RegisteredTool:
    name = "compensate_job"

    def __init__(self, name="compensate_job", scope=None):
        self.name = name
        self.connection_registration = {
            "server": "jobs",
            "transport": "streamable_http",
            "url": "https://jobs.example/mcp",
            "headers": {"X-Access-Key": "secret-value"},
            "scope": scope or ["compensate:compensate_job"],
        }


def _manager(store, callback, *, tools=None):
    return AsyncMCPTaskManager(
        store,
        mcp_call=callback,
        tools=tools if tools is not None else {
            "compensate_job": _RegisteredTool(),
            "watch_job": object(),
        },
    )


def _body(task, **overrides):
    body = {
        "action": "compensate",
        "reason": "已确认需要撤销外部副作用",
        "confirm": True,
        "expectedStateVersion": task["adminVersion"],
        "userId": task["userId"],
        "conversationId": task["conversationId"],
    }
    body.update(overrides)
    return body


async def _response_call(*args, **kwargs):
    return {"compensated": True, "undo_ref": "undo-1"}


@pytest.mark.asyncio
async def test_compensation_success_uses_handle_reason_and_is_deduplicated(tmp_path):
    store = SQLiteTaskStore(tmp_path / "tasks.db")
    calls = []

    async def call(tool, arguments, **kwargs):
        calls.append((tool, arguments, kwargs))
        return {"compensated": True, "undo_ref": "undo-1"}

    manager = _manager(store, call)
    store.upsert("user-1", "conversation-1", _task())
    task = store.get("user-1", "conversation-1", "task-1")
    assert task is not None

    result = await manager.intervene("task-1", _body(task))

    assert result["compensated"] is True
    assert result["undo_ref"] == "undo-1"
    assert len(calls) == 1
    assert calls[0][0] == "compensate_job"
    assert calls[0][1] == {"handle": "handle-1", "reason": "已确认需要撤销外部副作用"}
    assert calls[0][2]["exact"] is True
    stored = store.get("user-1", "conversation-1", "task-1")
    assert stored is not None
    assert stored["admin"]["compensationState"] == "SUCCEEDED"
    assert stored["admin"]["undo_ref"] == "undo-1"
    assert stored["admin"]["audit"][-1]["action"] == "compensate"
    assert "secret-value" not in str(result)

    with pytest.raises(ValueError):
        await manager.intervene("task-1", _body(task))
    assert len(calls) == 1
    await manager.shutdown()
    store.close()


@pytest.mark.asyncio
async def test_compensation_requires_failure_contract_registration_and_connection(tmp_path):
    async def call(*args, **kwargs):
        return {"compensated": True, "undo_ref": "undo-1"}

    cases = [
        _task(task_id="running", state="RUNNING", schedulerState="PENDING", terminalState=None,
              terminalLockedAt=None),
        _task(task_id="no-contract", contract=None),
        _task(task_id="bad-hash", contract={**_contract(), "contractHash": "bad"}),
        _task(task_id="missing-tool", contract=_contract(compensateTool="other_tool")),
        _task(task_id="expired", connCtx={**_task()["connCtx"], "expires_at": 1}),
        _task(task_id="wrong-route", connCtx={**_task()["connCtx"], "url": "https://other.example/mcp"}),
        _task(task_id="no-scope", connCtx={**_task()["connCtx"], "scope": ["task:read"]}),
        _task(task_id="no-handle", handle=None, contract=_contract(handle=None)),
    ]
    for value in cases:
        store = SQLiteTaskStore(":memory:")
        manager = _manager(store, call)
        store.upsert("user-1", "conversation-1", value)
        task = store.get("user-1", "conversation-1", value["id"])
        assert task is not None
        with pytest.raises(ValueError):
            await manager.intervene(value["id"], _body(task))
        await manager.shutdown()
        store.close()


@pytest.mark.asyncio
async def test_compensation_rejects_ambiguous_tool_and_checks_strict_response(tmp_path):
    async def response(*args, **kwargs):
        return {"compensated": 1, "undo_ref": "undo-1"}

    store = SQLiteTaskStore(tmp_path / "tasks.db")
    manager = _manager(store, response, tools={
        "compensate_job_a": _RegisteredTool(),
        "compensate_job_b": _RegisteredTool(),
    })
    value = _task(contract=_contract(compensateTool="compensate_job"))
    store.upsert("user-1", "conversation-1", value)
    task = store.get("user-1", "conversation-1", "task-1")
    assert task is not None
    with pytest.raises(ValueError):
        await manager.intervene("task-1", _body(task))

    manager = _manager(store, response)
    store.upsert("user-1", "conversation-1", _task(task_id="strict"))
    task = store.get("user-1", "conversation-1", "strict")
    assert task is not None
    result = await manager.intervene("strict", _body(task))
    assert result["compensated"] is False
    stored = store.get("user-1", "conversation-1", "strict")
    assert stored is not None
    assert stored["admin"]["compensationState"] == "UNKNOWN"
    await manager.shutdown()
    store.close()


@pytest.mark.asyncio
async def test_compensation_false_missing_undo_timeout_and_cancel_are_unknown(tmp_path):
    async def false_call(*args, **kwargs):
        return {"compensated": False}

    async def missing_ref_call(*args, **kwargs):
        return {"compensated": True}

    async def timeout_call(*args, **kwargs):
        raise asyncio.TimeoutError

    async def canceled_call(*args, **kwargs):
        raise asyncio.CancelledError

    callbacks = [
        (false_call, "FAILED", False),
        (missing_ref_call, "UNKNOWN", False),
        (timeout_call, "UNKNOWN", False),
        (canceled_call, "UNKNOWN", True),
    ]
    for index, (callback, expected_state, raises_cancel) in enumerate(callbacks):
        store = SQLiteTaskStore(":memory:")
        manager = _manager(store, callback)
        task_value = _task(task_id=f"task-{index}")
        store.upsert("user-1", "conversation-1", task_value)
        task = store.get("user-1", "conversation-1", task_value["id"])
        assert task is not None
        if raises_cancel:
            with pytest.raises(asyncio.CancelledError):
                await manager.intervene(task_value["id"], _body(task))
        else:
            result = await manager.intervene(task_value["id"], _body(task))
            assert result["compensated"] is False
        stored = store.get("user-1", "conversation-1", task_value["id"])
        assert stored is not None
        assert stored["admin"]["compensationState"] == expected_state
        await manager.shutdown()
        store.close()


@pytest.mark.asyncio
async def test_task_key_branch_is_used_only_for_cancel(tmp_path):
    calls = []

    async def call(tool, arguments, **kwargs):
        calls.append((tool, arguments))
        return {"canceled": True}

    store = SQLiteTaskStore(tmp_path / "tasks.db")
    manager = AsyncMCPTaskManager(store, mcp_call=call, tools={
        "watch_job": object(),
        "cancel_job": _RegisteredTool(
            "cancel_job",
            ["cancel:cancel_job", "compensate:compensate_job"]
        ),
    })
    value = _task(
        handle=None,
        state="NEEDS_HUMAN",
        schedulerState="NEEDS_HUMAN",
        terminalState=None,
        terminalLockedAt=None,
        connCtx={
            **_task()["connCtx"],
            "scope": ["cancel:cancel_job", "compensate:compensate_job"],
        },
        contract=_contract(compensateTool=None),
        taskKey="task-key-only",
    )
    store.upsert("user-1", "conversation-1", value)
    task = store.get("user-1", "conversation-1", "task-1")
    assert task is not None
    result = await manager.intervene("task-1", _body(task, action="cancel"))
    assert result["terminalState"] == "CANCELED"
    assert calls and calls[0][1] == {"task_key": "task-key-only", "reason": "已确认需要撤销外部副作用"}
    await manager.shutdown()
    store.close()
