"""已编译的调度图应使用当前工具与投递入口。"""

from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from react_agent.long_tasks import AsyncMCPTaskManager, SQLiteTaskStore


async def test_watch_uses_replaced_tool_for_legacy_task() -> None:
    """无连接上下文的旧任务应使用同名新工具，不再访问旧工具。"""
    old = SimpleNamespace(ainvoke=AsyncMock())
    new = SimpleNamespace(ainvoke=AsyncMock(return_value={"status": "RUNNING", "state_version": 2}))
    with closing(SQLiteTaskStore(":memory:")) as store:
        store.upsert("u", "c", {"id": "job", "watchTool": "poll", "stateVersion": 1})
        manager = AsyncMCPTaskManager(store, tools={"poll": old})
        manager.set_tools({"poll": new})
        await manager.run_once()
        await manager.shutdown()

        old.ainvoke.assert_not_awaited()
        new.ainvoke.assert_awaited_once()
        assert store.get("u", "c", "job")["stateVersion"] == 2


async def test_wakeup_retry_uses_current_callback(monkeypatch: pytest.MonkeyPatch) -> None:
    """适配器拒收不应当场改投；移除后重试才由新回调接收原通知。"""
    now = 1000.0
    monkeypatch.setattr("time.time", lambda: now)
    adapter = SimpleNamespace(deliver=AsyncMock(return_value=False))
    old, new = AsyncMock(), AsyncMock()
    with closing(SQLiteTaskStore(":memory:")) as store:
        store.upsert("u", "c", {"id": "job"})
        lock = store.lock_terminal_and_derive_wakeup(
            "u", "c", "job", owner="worker", terminal_state="SUCCEEDED", state_version=1,
            evidence={}, proof_chain={}, result={"report": "ok"}, wakeup_delay_seconds=0,
        )
        manager = AsyncMCPTaskManager(store, wakeup_adapter=adapter, terminal_callback=old)
        await manager.run_once()
        manager.wakeup_adapter = None
        manager.terminal_callback = new
        now = store.get("u", "c", lock["wakeupTaskId"])["nextCheckAt"]
        await manager.run_once()
        await manager.shutdown()

        adapter.deliver.assert_awaited_once()
        old.assert_not_called()
        new.assert_awaited_once()
        user, session, parent, state, result = new.await_args.args
        assert (user, session, parent["id"], state, result) == (
            "u", "c", "job", "SUCCEEDED", {"report": "ok"},
        )
        assert parent["wakeupKey"] == adapter.deliver.await_args.args[3]["wakeupKey"]
        assert store.get("u", "c", lock["wakeupTaskId"])["state"] == "DONE"
