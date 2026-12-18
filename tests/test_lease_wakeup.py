"""模拟 WATCH 在外部调用期间丢租约、WAKEUP 在 ACK 前后中断。"""

from __future__ import annotations

import asyncio
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from react_agent.long_tasks.manager import AsyncMCPTaskManager
from react_agent.long_tasks.mcp_client import MCPCallError
from react_agent.long_tasks.nominator import parse_async_task_submission
from react_agent.long_tasks.store import SQLiteTaskStore


async def test_watch_interval_survives_restart_and_rejects_foreign_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """每次重开仓库，只有当前任务的有效版本能修改持续间隔和状态。"""
    now = 1000.0
    monkeypatch.setattr("time.time", lambda: now)
    declaration = {
        "family": "job", "handle": "h1", "watchTool": "poll",
        "pollIntervalSeconds": 300, "stateField": "jobPhase",
        "terminal": {"success": ["PUBLISHED"]},
    }
    task = parse_async_task_submission(
        {"_meta": {"io.mcp.longtask": declaration}}, submit_tool="submit", now=now,
    )
    assert task
    path = tmp_path / "tasks.db"
    with closing(SQLiteTaskStore(path)) as store:
        store.upsert("u", "c", task)

    async def check(version: int, delay: float, interval: float, **fields: Any) -> dict[str, Any]:
        nonlocal now
        payload = {"jobPhase": "RUNNING", "stateVersion": version, **fields}
        poll = AsyncMock(return_value={"structuredContent": payload})
        with closing(SQLiteTaskStore(path)) as store:
            manager = AsyncMCPTaskManager(store, tools={"poll": True}, mcp_call=poll)
            monkeypatch.setattr(manager, "ensure_started", lambda: None)
            assert await manager.restore() == 1
            before = store.get("u", "c", task["id"])
            now = before["nextCheckAt"] - 0.1
            await manager.run_once()
            poll.assert_not_awaited()
            now = before["nextCheckAt"]
            await manager.run_once()
            poll.assert_awaited_once()
            row = store.get("u", "c", task["id"])
            await manager.shutdown()
            assert row["contract"] == task["contract"]
            assert row["pollIntervalSeconds"] == interval
            assert row["nextCheckAt"] == now + delay
            assert not row["terminalLockedAt"] and len(store.list()) == 1
            return row

    await check(1, 300, 300, nextPollIntervalSeconds=300)
    await check(2, 300, 300)
    await check(3, 30, 30, next_poll_interval_seconds="30", handle="h1")
    await check(4, 30, 30)
    await check(5, 7, 30, retry_after=7)
    valid = await check(6, 30, 30, nextPollIntervalSeconds="inf", retry_after=-2)
    stale = await check(1, 30, 30, nextPollIntervalSeconds=600, retryAfter=1)
    assert stale["lastError"]["type"] == "stale_state_version"
    for phase in ("QUEUED", "PUBLISHED"):
        foreign = await check(99, 30, 30, taskHandle="h2", jobPhase=phase,
                              nextPollIntervalSeconds=1, retry_after=2)
        assert foreign["lastError"]["type"] == "handle_mismatch"
        for key in ("stateVersion", "state", "lastResult", "lastStatus", "pollCount", "proofChain"):
            assert foreign[key] == valid[key]
    rejected = await check(7, 30, 30, jobPhase="PUBLISHED", business_completed=False)
    assert rejected["lastError"]["conflicts"] == [{"type": "business_not_completed"}]
    assert rejected["stateVersion"] == 6 and not rejected["proofChain"]
    await check(8, 4, 15, nextPollIntervalSeconds=15, retry_after=4)
    await check(9, 15, 15)


async def test_watch_timeout_preempts_future_dynamic_poll(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """超时优先于 nextCheckAt，扫描与 SQLite 原子领取采用同一判断。"""
    now = 1000.0
    monkeypatch.setattr("time.time", lambda: now)
    task = parse_async_task_submission(
        {"_meta": {"io.mcp.longtask": {
            "family": "job", "handle": "h", "watchTool": "poll",
            "pollIntervalSeconds": 300, "timeoutSeconds": 60,
            "terminal": {"success": ["PUBLISHED"]},
        }}},
        submit_tool="submit",
        now=now,
    )
    assert task
    with closing(SQLiteTaskStore(":memory:")) as store:
        store.upsert("u", "c", task)
        poll = AsyncMock(return_value={"status": "PUBLISHED"})
        manager = AsyncMCPTaskManager(store, tools={"poll": True}, mcp_call=poll)
        monkeypatch.setattr(manager, "ensure_started", lambda: None)
        now = 1061.0
        await manager.run_once()
        current = store.get("u", "c", task["id"])
        assert not poll.await_args_list
        assert current["terminalState"] == "TIMEOUT"
        assert current["terminalLockedAt"]
        assert current["nextCheckAt"] is None
        await manager.shutdown()


async def test_watch_uses_declared_state_field_through_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """外层 OK 仅代表调用成功；轮询、终态锁和通知必须采用同一条业务证据。"""
    now = 1000.0
    monkeypatch.setattr("time.time", lambda: now)
    declaration = {
        "family": "job",
        "taskKey": "job-1",
        "watchTool": "poll",
        "stateField": "jobPhase",
        "terminal": {"success": ["SUCCEEDED"], "failure": ["FAILED"], "canceled": ["CANCELED"]},
        "evidenceRequired": ["state_field", "state_version"],
    }
    task = parse_async_task_submission(
        {"taskId": "job-1", "status": "SUBMITTED", "_meta": {"io.mcp.longtask": declaration}},
        submit_tool="submit",
        now=now,
    )
    assert task is not None
    poll = AsyncMock(
        side_effect=[
            {"status": "OK", "data": {"jobPhase": "RUNNING", "state_version": 1}},
            {
                "status": "OK",
                "data": {"jobPhase": "SUCCEEDED", "state_version": 2, "result_ref": "out"},
            },
        ]
    )
    adapter = AsyncMock()
    adapter.deliver.return_value = True
    with closing(SQLiteTaskStore(":memory:")) as store:
        manager = AsyncMCPTaskManager(
            store, mcp_call=poll, tools={"poll": True}, wakeup_adapter=adapter
        )
        try:
            await manager.register("u", "c", task)
            now = task["nextCheckAt"]
            await manager.run_once()
            running = store.get("u", "c", task["id"])
            assert running["state"] == running["lastStatus"] == "RUNNING"
            assert not running["terminalLockedAt"] and not manager.list_tasks(kind="WAKEUP")
            adapter.deliver.assert_not_awaited()

            now = running["nextCheckAt"]
            await manager.run_once()
            parent = store.get("u", "c", task["id"])
            assert parent["terminalState"] == parent["evidence"]["state_field"] == "SUCCEEDED"
            (wake,) = manager.list_tasks(kind="WAKEUP")
            now = wake["nextCheckAt"]
            await manager.run_once()
            await manager.run_once()
            adapter.deliver.assert_awaited_once()
            user, session, _, payload = adapter.deliver.await_args.args
            assert (user, session, payload["terminalState"], payload["stateVersion"]) == (
                "u",
                "c",
                "SUCCEEDED",
                2,
            )
            assert payload["evidence"] == parent["evidence"]
            assert store.get("u", "c", task["id"])["wakeupState"] == "DONE"
        finally:
            await manager.shutdown()


@pytest.mark.parametrize("outcome", ["running", "stale", "rejected", "success", "retry", "failure"])
@pytest.mark.parametrize("successor", ["active", "pending", "terminal"])
async def test_late_watch_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
    successor: str,
) -> None:
    """同名接管者无论持租、已重排还是已锁终态，都不能被旧结果或 finally 覆盖。"""
    path = tmp_path / "tasks.db"
    now = 1000.0
    monkeypatch.setattr("time.time", lambda: now)
    started, resume = asyncio.Event(), asyncio.Event()

    async def slow(*args: Any, **kwargs: Any) -> dict[str, Any]:
        started.set()
        await resume.wait()
        if outcome == "failure":
            raise MCPCallError("tool_not_found", "missing", retryable=False)
        if outcome == "retry":
            raise RuntimeError("temporary")
        return {
            "running": {"status": "RUNNING", "state_version": 99},
            "stale": {"status": "RUNNING", "state_version": 0},
            "rejected": {"status": "SUCCEEDED"},
            "success": {"status": "SUCCEEDED", "state_version": 99, "result_ref": "old"},
        }[outcome]

    with closing(SQLiteTaskStore(path)) as a, closing(SQLiteTaskStore(path)) as b:
        a.upsert("u", "c", {"id": "t", "watchTool": "poll", "stateVersion": 1})
        old = AsyncMCPTaskManager(
            a, owner="worker", lease_seconds=5, mcp_call=slow, tools={"poll": True}
        )
        fast = AsyncMock(
            return_value={
                "status": "SUCCEEDED" if successor == "terminal" else "RUNNING",
                "state_version": 2,
                "result_ref": "new",
            }
        )
        new = AsyncMCPTaskManager(b, owner="worker", mcp_call=fast, tools={"poll": True})
        pending = asyncio.create_task(old._advance_watch("u", "c", "t"))
        try:
            await asyncio.wait_for(started.wait(), 3)
            await new.run_once()
            fast.assert_not_awaited()
            now += 6
            if successor == "active":
                expected = b.claim("u", "c", "t", "worker", 30)
                assert expected and expected["leaseEpoch"] == 2
            else:
                await new.run_once()
                fast.assert_awaited_once()
                expected = b.get("u", "c", "t")
                assert expected["stateVersion"] == 2 and expected["leaseOwner"] is None
                assert bool(expected.get("terminalState")) == (successor == "terminal")
        finally:
            resume.set()
            await pending
        assert a.get("u", "c", "t") == expected
        assert len(a.list()) == (2 if successor == "terminal" else 1)


async def test_legacy_token_expires_with_watch(monkeypatch: pytest.MonkeyPatch) -> None:
    """旧任务令牌可能晚于任务租约过期；异主接管后应能立即轮询。"""
    monkeypatch.setattr("time.time", lambda: 1000.0)
    with closing(SQLiteTaskStore(":memory:")) as store:
        store.upsert(
            "u",
            "c",
            {
                "id": "t",
                "watchTool": "poll",
                "leaseOwner": "old",
                "leaseUntil": 999,
                "executionToken": {
                    "holder": "old",
                    "state": "HELD_SCHED",
                    "version": 2,
                    "leaseUntil": 1010,
                },
            },
        )
        poll = AsyncMock(return_value={"status": "RUNNING"})
        manager = AsyncMCPTaskManager(store, owner="new", mcp_call=poll, tools={"poll": True})
        await manager.run_once()
        poll.assert_awaited_once()
        assert store.get("u", "c", "t")["executionToken"]["version"] == 3


async def test_cancel_and_terminal_fences(monkeypatch: pytest.MonkeyPatch) -> None:
    """异主活租约不能冒领；取消成功后，迟到写、重放与二次取消均无效。"""
    now = 1000.0
    monkeypatch.setattr("time.time", lambda: now)
    with closing(SQLiteTaskStore(":memory:")) as store:
        manager = AsyncMCPTaskManager(store, owner="b")
        store.upsert("u", "c", {"id": "t"})
        old = store.claim("u", "c", "t", "a", 1)
        conflict = await manager.cancel_task("t")
        assert not conflict["cancelled"] and conflict["reason"] == "lease_conflict"
        assert store.get("u", "c", "t") == old
        now += 2
        assert not store.complete("u", "c", "t", old, "a")
        assert (await manager.cancel_task("t"))["cancelled"]
        assert not (await manager.cancel_task("t"))["cancelled"]
        assert not store.complete("u", "c", "t", old, "a")
        store.update("u", "c", old)
        store.upsert("u", "c", {"id": "t"})
        assert store.get("u", "c", "t")["terminalState"] == "CANCELED"
        assert len(store.list()) == 2


def _wake(store: SQLiteTaskStore) -> str:
    store.upsert("u", "c", {"id": "t"})
    return store.lock_terminal_and_derive_wakeup(
        "u",
        "c",
        "t",
        owner="a",
        terminal_state="SUCCEEDED",
        state_version=1,
        evidence={},
        proof_chain={},
        result={},
        wakeup_delay_seconds=0,
        now=1000,
    )["wakeupTaskId"]


async def test_crash_after_ack(tmp_path: Path) -> None:
    """重开数据库后只补 DONE，并同步父任务，不再调用宿主。"""
    path = tmp_path / "tasks.db"
    with closing(SQLiteTaskStore(path)) as store:
        key = ("u", "c", _wake(store))
        assert store.claim_wakeup(*key, "a", 10, now=1001)
        assert store.ack_wakeup(*key, "a", now=1002)
        store.fail_wakeup(*key, "a", "late", now=1003)
        assert store.get(*key)["state"] == "ACKED"
    with closing(SQLiteTaskStore(path)) as store:
        adapter = AsyncMock()
        manager = AsyncMCPTaskManager(store, owner="b", wakeup_adapter=adapter)
        try:
            assert await manager.restore() == 1
            await manager.run_once()
            await manager.run_once()
            adapter.deliver.assert_not_awaited()
            assert store.get(*key)["state"] == "DONE"
            parent = store.get("u", "c", "t")
            assert parent["wakeupState"] == "DONE" and parent["terminalNotifiedAt"]
        finally:
            await manager.shutdown()


async def test_crash_before_ack(monkeypatch: pytest.MonkeyPatch) -> None:
    """超时回收须复核当前派发，不能重复扣减重试额度或回滚新租约。"""
    now = 1062.0
    monkeypatch.setattr("time.time", lambda: now)
    with closing(SQLiteTaskStore(":memory:")) as store:
        key = ("u", "c", _wake(store))
        assert store.claim_wakeup(*key, "a", 10, now=1001)
        assert not store.ack_wakeup(*key, "a", now=1012)
        adapter = AsyncMock()
        adapter.deliver.return_value = True
        manager = AsyncMCPTaskManager(store, owner="b", wakeup_adapter=adapter)
        await manager.run_once()
        retry = store.get(*key)
        assert retry["retryCount"] == 1 and retry["state"] == "PENDING"
        store.fail_wakeup(*key, "a", "late")
        assert store.get(*key) == retry
        now = retry["nextCheckAt"]
        await manager.run_once()
        adapter.deliver.assert_awaited_once()
        assert store.get(*key)["state"] == "DONE"


async def test_cancel_during_poll() -> None:
    """本实例取消成功后，仍在执行的调用即使返回更高版本也不可写回。"""
    with closing(SQLiteTaskStore(":memory:")) as store:
        store.upsert("u", "c", {"id": "t", "watchTool": "poll"})

        async def poll(*args: Any, **kwargs: Any) -> dict[str, Any]:
            assert (await manager.cancel_task("t"))["cancelled"]
            return {"status": "RUNNING", "state_version": 99}

        manager = AsyncMCPTaskManager(store, mcp_call=poll, tools={"poll": True})
        await manager._advance_watch("u", "c", "t")
        task = store.get("u", "c", "t")
        assert task["terminalState"] == "CANCELED" and task["nextCheckAt"] is None
        assert task["executionToken"]["state"] == "RELEASED"
        assert len(manager.list_tasks(kind="WAKEUP")) == 1


async def test_cancel_loses_race_to_terminal() -> None:
    """外部取消工具返回前已锁定成功，不能误报取消成功或再派生通知。"""
    with closing(SQLiteTaskStore(":memory:")) as store:
        store.upsert("u", "c", {"id": "t", "cancelTool": "cancel"})

        async def cancel(*args: Any, **kwargs: Any) -> None:
            assert store.lock_terminal_and_derive_wakeup(
                "u",
                "c",
                "t",
                owner="worker",
                terminal_state="SUCCEEDED",
                state_version=2,
                evidence={},
                proof_chain={},
                result={},
            )["locked"]

        manager = AsyncMCPTaskManager(store, mcp_call=cancel)
        result = await manager.cancel_task("t")
        assert not result["cancelled"] and result["reason"] == "already_terminal"
        assert result["task"]["terminalState"] == "SUCCEEDED"
        assert len(store.list()) == 2


async def test_wakeup_fences_same_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    """同一 owner 的旧 ACK、失败及超时扫描都不能修改下一次派发。"""
    now = 1062.0
    monkeypatch.setattr("time.time", lambda: now)
    with closing(SQLiteTaskStore(":memory:")) as store:
        key = ("u", "c", _wake(store))
        old = store.claim_wakeup(*key, "a", 5, now=1001)
        manager = AsyncMCPTaskManager(store, owner="a")
        await manager.run_once()
        now = store.get(*key)["nextCheckAt"]
        new = store.claim_wakeup(*key, "a", 5)
        assert new and new["leaseEpoch"] > old["leaseEpoch"]
        state = {"user_id": "u", "conversation_id": "c", "wakeup_id": key[2], "wakeup": old}
        adapter = AsyncMock()
        manager.wakeup_adapter = adapter
        await manager._wakeup_deliver(state)
        adapter.deliver.assert_not_awaited()
        await manager._wakeup_complete(state)
        await manager._wakeup_fail(state)
        store.fail_wakeup(*key, None, "timeout", expected_epoch=old["leaseEpoch"])
        assert store.get(*key) == new


async def test_callback_failure_is_not_ack() -> None:
    with closing(SQLiteTaskStore(":memory:")) as store:
        key = ("u", "c", _wake(store))
        callback = AsyncMock(side_effect=RuntimeError("unavailable"))
        manager = AsyncMCPTaskManager(store, terminal_callback=callback)
        await manager.run_once()
        callback.assert_awaited_once()
        wake = store.get(*key)
        assert wake["state"] == "PENDING" and wake["retryCount"] == 1
        assert not store.get("u", "c", "t").get("terminalNotifiedAt")


async def test_stale_poll_events_survive_reschedule() -> None:
    with closing(SQLiteTaskStore(":memory:")) as store:
        store.upsert("u", "c", {"id": "t", "watchTool": "poll", "stateVersion": 5})
        poll = AsyncMock(return_value={"status": "RUNNING", "state_version": 3})
        manager = AsyncMCPTaskManager(store, mcp_call=poll, tools={"poll": True})
        for _ in range(2):
            task = store.get("u", "c", "t")
            store.update("u", "c", {**task, "nextCheckAt": 0})
            await manager.run_once()
        saved = store.get("u", "c", "t")
        assert saved["stateVersion"] == 5 and len(saved["lateEvents"]) == 2
