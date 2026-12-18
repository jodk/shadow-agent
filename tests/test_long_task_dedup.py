"""用独立 SQLite 连接验证登记原子性，以及用户、会话和旧键的隔离。"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from pathlib import Path
from threading import Barrier

from react_agent.long_tasks.manager import AsyncMCPTaskManager
from react_agent.long_tasks.store import SQLiteTaskStore


def test_concurrent_registration(tmp_path: Path) -> None:
    """同步起跑，且检查命中和未命中时的查重都发生在写事务内。"""
    barrier = Barrier(4)
    with ExitStack() as stack:
        stores = [
            stack.enter_context(closing(SQLiteTaskStore(tmp_path / "tasks.db")))
            for _ in range(barrier.parties)
        ]

        def register(index: int) -> str:
            store = stores[index]
            manager = AsyncMCPTaskManager(store)
            queries: list[str] = []
            store._conn.set_trace_callback(queries.append)

            async def submit() -> str:
                barrier.wait(timeout=10)
                try:
                    task = await manager.register(
                        "u",
                        "c",
                        {
                            "id": str(index),
                            "dedupKey": "same",
                            "nextCheckAt": 1e12,
                        },
                    )
                    return task["id"]
                finally:
                    await manager.shutdown()

            winner = asyncio.run(submit())
            assert queries[0] == "BEGIN IMMEDIATE"
            assert "dedup_key" in queries[1]
            assert queries[-1] == "COMMIT"
            return winner

        with ThreadPoolExecutor(barrier.parties) as pool:
            ids = set(pool.map(register, range(barrier.parties)))
        assert len(ids) == 1
        assert [row["id"] for row in stores[0].list()] == list(ids)


async def test_scope_and_replay(tmp_path: Path) -> None:
    """同名任务可在不同会话存在；单条件查询不能退化为全库查找。"""
    with closing(SQLiteTaskStore(tmp_path / "tasks.db")) as store:
        manager = AsyncMCPTaskManager(store)
        try:
            for user, session in [("a", "x"), ("a", "y"), ("b", "x")]:
                await manager.register(
                    user,
                    session,
                    {
                        "id": "t",
                        "taskId": "external",
                        "dedupKey": "job",
                        "stateVersion": 7,
                    },
                )
                assert (await manager.cancel_task("t", user_id=user, conversation_id=session))[
                    "cancelled"
                ]
            assert manager.get_task("t", conversation_id="y")["userId"] == "a"
            assert manager.get_task("t", user_id="b")["conversationId"] == "x"
            assert manager.get_task("t", user_id="other") is None
            assert manager.get_task("t", conversation_id="other") is None
            assert await manager.cancel_task("t", user_id="") is None
            wakes = manager.list_tasks(kind="WAKEUP")
            assert {(w["taskId"], w["stateVersion"]) for w in wakes} == {("external", 7)}
            assert len({w["wakeupKey"] for w in wakes}) == len(wakes) == 3
            assert len({w["id"] for w in wakes}) == 3
            for wake in wakes:
                parent = store.get(wake["userId"], wake["conversationId"], "t")
                assert parent["wakeupTaskId"] == wake["id"]
                assert parent["wakeupKey"] == wake["wakeupKey"]
            # 无 dedupKey 的老调用也不能通过主键重放覆盖已锁定的任务。
            replay = await manager.register("a", "x", {"id": "t"})
            assert replay["terminalState"] == "CANCELED"
        finally:
            await manager.shutdown()


def test_legacy_rows_remain_readable(tmp_path: Path) -> None:
    """历史重复记录不强制建唯一索引；旧全局键不能向别的会话暴露结果。"""
    path = tmp_path / "tasks.db"
    with closing(SQLiteTaskStore(path)) as store:
        for n in (1, 2):
            store.upsert("a", "x", {"id": str(n), "dedupKey": "old", "createdAt": n})
        store.upsert(
            "a",
            "x",
            {
                "id": "wake",
                "kind": "WAKEUP",
                "watchTaskId": "1",
                "wakeupKey": "job-WAKEUP-1",
                "state": "DONE",
            },
        )
        store.upsert("b", "y", {"id": "1", "state": "SUCCEEDED", "wakeupKey": "job-WAKEUP-1"})
    with closing(SQLiteTaskStore(path)) as store:
        assert store.find_by_dedup_key("a", "x", "old")["id"] == "1"
        assert store.claim("b", "y", "1", "other", 5) is None
        duplicate = store.lock_terminal_and_derive_wakeup(
            "b",
            "y",
            "1",
            owner="other",
            terminal_state="FAILED",
            state_version=2,
            evidence={},
            proof_chain={},
            result={},
        )
        assert duplicate["duplicate"] and duplicate["wakeup"] is None
        assert store.get("a", "x", "wake")["wakeupKey"] == "job-WAKEUP-1"
        assert len(store.list()) == 4
