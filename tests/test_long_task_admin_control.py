"""长任务管理控制面的回归测试。

这些测试覆盖管理台真正依赖的五个入口，确保配置热切换和人工处置不会
绕过调度租约、任务投影和本地管理版本。
"""
from __future__ import annotations

import asyncio

import pytest

from react_agent.config import AppConfig
from react_agent.long_tasks.manager import AsyncMCPTaskManager
from react_agent.long_tasks.store import SQLiteTaskStore


def _task(task_id: str = "task-1", **overrides):
    value = {
        "kind": "WATCH",
        "id": task_id,
        "state": "NEEDS_HUMAN",
        "schedulerState": "NEEDS_HUMAN",
        "stateVersion": 7,
        "nextCheckAt": 0,
        "createdAt": "2026-12-18T00:00:00+00:00",
        "updatedAt": "2026-12-18T00:00:00+00:00",
        "taskKey": "job-1",
        "watchTool": "watch_job",
        "contract": {
            "specVersion": "1.0",
            "watchTool": "watch_job",
            "connCtxSummary": {"server": "jobs"},
        },
        "connCtx": {
            "captured_by": "agent",
            "server": "jobs",
            "transport": "streamable_http",
            "url": "https://jobs.example/mcp",
            "headers": {"Authorization": "Bearer secret-value"},
        },
        "lastResult": {"token": "secret-value", "progress": 40},
    }
    value.update(overrides)
    return value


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


@pytest.mark.asyncio
async def test_pause_blocks_new_scan_and_resume_reopens_scheduler(tmp_path):
    store = SQLiteTaskStore(tmp_path / "tasks.db")
    calls = []

    async def call(*args, **kwargs):
        calls.append((args, kwargs))
        return {"status": "RUNNING"}

    manager = AsyncMCPTaskManager(store, mcp_call=call, tools={"watch_job": object()})
    store.upsert("u", "c", _task())

    assert manager.try_pause() is True
    await manager.run_once()
    assert calls == []
    assert manager._pause_requested is True

    manager.resume()
    assert manager._pause_requested is False
    await manager.shutdown()
    store.close()


def test_admin_tasks_only_returns_redacted_watch_projection(tmp_path):
    store = SQLiteTaskStore(tmp_path / "tasks.db")
    manager = AsyncMCPTaskManager(store)
    store.upsert("u", "c", _task())
    store.upsert("u", "c", {"kind": "WAKEUP", "id": "wakeup-1", "state": "PENDING"})

    projected = manager.admin_tasks()

    assert len(projected) == 1
    assert projected[0]["id"] == "task-1"
    assert projected[0]["stateVersion"] == projected[0]["adminVersion"]
    assert "connCtx" not in projected[0]
    assert "secret-value" not in str(projected[0])
    store.close()


@pytest.mark.asyncio
async def test_intervene_delegates_to_cas_checked_ack(tmp_path):
    store = SQLiteTaskStore(tmp_path / "tasks.db")
    manager = AsyncMCPTaskManager(store)
    store.upsert("u", "c", _task())
    current = store.get("u", "c", "task-1")
    assert current is not None
    expected = current["adminVersion"]

    result = await manager.intervene(
        "task-1",
        {
            "action": "ack",
            "reason": "已完成人工核对",
            "confirm": True,
            "expectedStateVersion": expected,
            "userId": "u",
            "conversationId": "c",
        },
    )

    assert result["intervention"]["action"] == "ack"
    assert manager._intervening == 0
    assert store.get("u", "c", "task-1")["adminVersion"] > expected
    await manager.shutdown()
    store.close()


def test_dependency_check_allows_prompt_change_and_rejects_mcp_route_change(tmp_path):
    class RegisteredTool:
        name = "watch_job"
        connection_registration = {
            "server": "jobs",
            "transport": "streamable_http",
            "url": "https://jobs.example/mcp",
        }

    store = SQLiteTaskStore(tmp_path / "tasks.db")
    manager = AsyncMCPTaskManager(store, tools={"watch_job": RegisteredTool()})
    store.upsert("u", "c", _task())

    manager.check_dependencies(_config(), _config(prompt="新提示词"))
    with pytest.raises(ValueError, match="MCP"):
        manager.check_dependencies(_config(), _config(url="https://other.example/mcp"))
    store.close()


@pytest.mark.asyncio
async def test_pause_rejects_in_flight_child_and_intervention():
    manager = AsyncMCPTaskManager(SQLiteTaskStore(":memory:"))
    pending = asyncio.create_task(asyncio.sleep(0.01))
    manager._child_tasks.add(pending)
    assert manager.try_pause() is False
    await pending
    manager._child_tasks.discard(pending)
    manager._intervening = 1
    assert manager.try_pause() is False
    manager._intervening = 0
    await manager.shutdown()
