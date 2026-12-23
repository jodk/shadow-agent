"""长任务管理投影、人工处置和调度闸门专项测试。"""
from __future__ import annotations

import asyncio

import pytest

from react_agent.config import AppConfig
from react_agent.long_tasks import proof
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
        "evidenceRequired": ["state_field", "result_ref", "result_version"],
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
        "state": "NEEDS_HUMAN",
        "schedulerState": "NEEDS_HUMAN",
        "stateVersion": "remote-version",
        "progress": 100,
        "retryCount": 3,
        "lastError": {"type": "max_retries_exceeded"},
        "evidence": {
            "state_field": "FAILED",
            "result_ref": "artifact://result-1",
            "result_version": 7,
            "result_summary": "任务失败",
        },
        "proofChain": [],
        "nextCheckAt": 0,
        "createdAt": "2026-12-18T00:00:00+00:00",
        "updatedAt": "2026-12-18T00:00:00+00:00",
        "taskKey": "task-key-1",
        "handle": "handle-1",
        "watchTool": "watch_job",
        "contract": _contract(),
        "connCtx": {
            "captured_by": "agent",
            "server": "jobs",
            "transport": "streamable_http",
            "url": "https://jobs.example/mcp",
            "headers": {"X-Access-Key": "secret-value"},
            "scope": ["compensate:compensate_job", "cancel:cancel_job"],
            "expires_at": 4102444800,
        },
    }
    task.update(overrides)
    return task


class _RegisteredTool:
    def __init__(self, name: str, *, scope: list[str] | None = None):
        self.name = name
        self.connection_registration = {
            "server": "jobs",
            "transport": "streamable_http",
            "url": "https://jobs.example/mcp",
            "headers": {"X-Access-Key": "secret-value"},
            "scope": scope or ["compensate:compensate_job", "cancel:cancel_job"],
        }


def _manager(store: SQLiteTaskStore, **kwargs) -> AsyncMCPTaskManager:
    tools = {
        "watch_job": _RegisteredTool("watch_job"),
        "cancel_job": _RegisteredTool("cancel_job"),
        "compensate_job": _RegisteredTool("compensate_job"),
    }
    return AsyncMCPTaskManager(store, tools=tools, **kwargs)


def _body(task: dict, action: str, **overrides) -> dict:
    body = {
        "action": action,
        "reason": "管理员已核对任务状态",
        "confirm": True,
        "expectedStateVersion": task["adminVersion"],
        "userId": task["userId"],
        "conversationId": task["conversationId"],
    }
    body.update(overrides)
    return body


def _config(*, url: str = "https://jobs.example/mcp", prompt: str = "旧提示词"):
    return AppConfig.model_validate(
        {
            "models": {
                "active": "default",
                "presets": [{
                    "id": "default",
                    "name": "默认模型",
                    "base_url": "https://model.example/v1",
                    "api_key": "test-key",
                    "model": "demo",
                }],
            },
            "agent": {"system_prompt": prompt, "vector_enabled": False},
            "tools": {
                "mcp_servers": [
                    {
                        "name": "jobs",
                        "enabled": True,
                        "transport": "streamable_http",
                        "url": url,
                    }
                ]
            },
        }
    )


def test_admin_projection_uses_local_admin_version_and_proof_shape(tmp_path):
    store = SQLiteTaskStore(tmp_path / "tasks.db")
    manager = _manager(store)
    chain = proof.build_terminal_proof(
        None,
        {
            "state_field": "FAILED",
            "state_version": 7,
            "result_ref": "artifact://result-1",
            "result_version": 7,
            "result_summary": "失败",
            "handle": "handle-1",
        },
        {"ok": True, "sources": ["state_field", "result_ref"], "sourceCount": 2},
        terminal_state="FAILED",
    )["chain"]
    value = _task(
        state="FAILED",
        schedulerState="DONE",
        terminalState="FAILED",
        terminalLockedAt="2026-12-18T01:00:00+00:00",
        proofChain=chain,
    )
    store.upsert("user-1", "conversation-1", value)

    projected = manager.admin_tasks()

    assert len(projected) == 1
    item = projected[0]
    assert item["kind"] == "WATCH"
    assert item["stateVersion"] == item["adminVersion"]
    assert isinstance(item["stateVersion"], int)
    assert item["stateVersion"] != "remote-version"
    assert item["progress"] == 100
    assert proof.verify_proof_chain(item["proofChain"])
    assert {"id", "userId", "conversationId", "kind", "state", "stateVersion",
            "terminalState", "progress", "retryCount", "lastError", "evidence",
            "proofChain", "wakeupState", "intervention", "actions",
            "compensateTool"}.issubset(item)
    assert "connCtx" not in item
    assert "secret-value" not in str(item)
    store.close()


@pytest.mark.asyncio
async def test_intervention_body_identity_version_and_actions(tmp_path):
    store = SQLiteTaskStore(tmp_path / "tasks.db")
    manager = _manager(store)
    store.upsert("user-1", "conversation-1", _task())
    task = store.get("user-1", "conversation-1", "task-1")
    assert task is not None

    with pytest.raises(ValueError):
        await manager.intervene("task-1", {**_body(task, "ack"), "extra": 1})
    with pytest.raises(ValueError):
        await manager.intervene("task-1", {**_body(task, "ack"), "confirm": 1})
    with pytest.raises(ValueError):
        await manager.intervene("task-1", {**_body(task, "ack"), "userId": "other"})
    with pytest.raises(ValueError):
        await manager.intervene("task-1", {**_body(task, "ack"), "expectedStateVersion": 0})
    with pytest.raises(ValueError):
        await manager.intervene("task-1", {**_body(task, "unknown")})

    acknowledged = await manager.intervene("task-1", _body(task, "ack"))
    assert acknowledged["intervention"]["action"] == "ack"
    assert manager._intervening == 0
    manager.store.close()


@pytest.mark.asyncio
async def test_resume_retry_wakeup_and_terminal_lock_rules(tmp_path):
    store = SQLiteTaskStore(tmp_path / "tasks.db")
    manager = _manager(store)
    paused = _task()
    store.upsert("user-1", "conversation-1", paused)
    current = store.get("user-1", "conversation-1", "task-1")
    assert current is not None
    resumed = await manager.intervene("task-1", _body(current, "resume"))
    assert resumed["state"] == "PENDING"

    parent = _task(
        task_id="wake-parent",
        state="NEEDS_HUMAN",
        schedulerState="NEEDS_HUMAN",
        wakeupKey="wake-key",
        wakeupTaskId="wake-1",
        wakeupState="FAILED",
    )
    wakeup = {
        "kind": "WAKEUP",
        "id": "wake-1",
        "state": "FAILED",
        "wakeupKey": "wake-key",
        "watchTaskId": "wake-parent",
        "retryCount": 2,
        "wakeupAckedAt": None,
    }
    store.upsert("user-1", "conversation-1", parent)
    store.upsert("user-1", "conversation-1", wakeup)
    current = store.get("user-1", "conversation-1", "wake-parent")
    assert current is not None
    retried = await manager.intervene("wake-parent", _body(current, "retry_wakeup"))
    assert retried["wakeupState"] == "PENDING"
    assert store.get("user-1", "conversation-1", "wake-1")["state"] == "PENDING"

    locked = _task(
        task_id="locked",
        state="FAILED",
        schedulerState="DONE",
        terminalState="FAILED",
        terminalLockedAt="2026-12-18T01:00:00+00:00",
    )
    store.upsert("user-1", "conversation-1", locked)
    current = store.get("user-1", "conversation-1", "locked")
    assert current is not None
    with pytest.raises(ValueError):
        await manager.intervene("locked", _body(current, "resume"))
    with pytest.raises(ValueError):
        await manager.intervene("locked", _body(current, "cancel"))
    await manager.shutdown()
    store.close()


@pytest.mark.asyncio
async def test_intervening_is_restored_after_success_exception_and_cancel(tmp_path):
    store = SQLiteTaskStore(tmp_path / "tasks.db")
    calls = []

    async def fail_call(*args, **kwargs):
        calls.append((args, kwargs))
        raise RuntimeError("remote failure")

    manager = _manager(store, mcp_call=fail_call)
    store.upsert("user-1", "conversation-1", _task())
    task = store.get("user-1", "conversation-1", "task-1")
    assert task is not None
    result = await manager.intervene("task-1", _body(task, "ack"))
    assert result["intervention"]["action"] == "ack"
    assert manager._intervening == 0

    failed = _task(
        task_id="failed",
        state="FAILED",
        schedulerState="DONE",
        terminalState="FAILED",
        terminalLockedAt="2026-12-18T01:00:00+00:00",
    )
    store.upsert("user-1", "conversation-1", failed)
    task = store.get("user-1", "conversation-1", "failed")
    assert task is not None
    result = await manager.intervene("failed", _body(task, "compensate"))
    assert result["compensated"] is False
    assert manager._intervening == 0
    assert store.get("user-1", "conversation-1", "failed")["admin"]["compensationState"] == "UNKNOWN"

    async def cancelled_call(*args, **kwargs):
        raise asyncio.CancelledError

    manager._mcp_call = cancelled_call
    canceled = _task(
        task_id="canceled",
        state="CANCELED",
        schedulerState="DONE",
        terminalState="CANCELED",
        terminalLockedAt="2026-12-18T01:00:00+00:00",
    )
    store.upsert("user-1", "conversation-1", canceled)
    task = store.get("user-1", "conversation-1", "canceled")
    assert task is not None
    with pytest.raises(asyncio.CancelledError):
        await manager.intervene("canceled", _body(task, "compensate"))
    assert manager._intervening == 0
    assert store.get("user-1", "conversation-1", "canceled")["admin"]["compensationState"] == "UNKNOWN"
    await manager.shutdown()
    store.close()


def test_pause_and_dependency_gate(tmp_path):
    class ActiveChild:
        def done(self):
            return False

    store = SQLiteTaskStore(tmp_path / "tasks.db")
    manager = _manager(store)
    store.upsert("user-1", "conversation-1", _task())
    manager._child_tasks.add(ActiveChild())
    assert manager.try_pause() is False
    manager._child_tasks.clear()
    manager._intervening = 1
    assert manager.try_pause() is False
    manager._intervening = 0
    assert manager.try_pause() is True
    manager.resume()
    manager.check_dependencies(_config(), _config(prompt="新提示词"))
    with pytest.raises(ValueError):
        manager.check_dependencies(_config(), _config(url="https://other.example/mcp"))
    store.close()
