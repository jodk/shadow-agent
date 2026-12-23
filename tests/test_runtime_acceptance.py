"""跨模块验收：工具声明、SQLite 恢复、证据校验与原会话投递。"""

from __future__ import annotations

from contextlib import asynccontextmanager, closing
from pathlib import Path
from typing import AsyncIterator
from unittest.mock import AsyncMock, create_autospec

import httpx
import pytest

from react_agent.api import create_app
from react_agent.long_tasks.context import task_scope
from react_agent.long_tasks.manager import AsyncMCPTaskManager
from react_agent.long_tasks.mcp_client import call_mcp_tool
from react_agent.long_tasks.observer import LongTaskToolObserver
from react_agent.long_tasks.proof import verify_proof_chain
from react_agent.long_tasks.store import SQLiteTaskStore
from react_agent.long_tasks.wakeup import SessionWakeupAdapter
from react_agent.memory.sqlite import SQLiteMemory
from react_agent.tools import Tool, ToolRegistry
from react_agent.agent import AgentEngine
from runtime_helpers import runtime_for_engine


async def test_declared_task_survives_manager_restart_and_delivers_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """重启后拒绝缺证据的成功状态，补齐后只给原会话投递一次。"""
    now = 1000.0
    monkeypatch.setattr("time.time", lambda: now)
    user, session = "qa-user", "qa-session"
    report = (tmp_path / "report-42.txt").as_uri()
    declaration = {
        "family": "local-report",
        "taskKey": "report-42",
        "handle": "handle-42",
        "watchTool": "get_report_status",
        "watchArgs": {"reportId": "report-42"},
        "stateField": "status",
        "terminal": {"success": ["SUCCEEDED"]},
        "evidenceRequired": ["state_field", "result_ref"],
        "pollIntervalSeconds": 15,
        "policySchema": {
            "first_delay": {"default": 0},
            "wakeup_first_delay_seconds": {"default": 0},
        },
    }
    submit = AsyncMock(return_value={
        "structuredContent": {"taskId": "report-42", "status": "SUBMITTED"},
        "_meta": {"io.mcp.longtask": declaration},
    })
    tool = Tool(
        "submit_report", "提交本地报告", {"type": "object"}, submit,
        connection_registration={
            "server": "local-reports",
            "transport": "streamable_http",
            "url": "http://localhost/status?token=private-url-token",
            "headers": {"Authorization": "Bearer private-header-token"},
        },
    )
    completed = {"status": "SUCCEEDED", "state_version": 2, "result_version": 2}
    watch = create_autospec(call_mcp_tool, side_effect=[
        {"structuredContent": {"status": "RUNNING", "state_version": 1}},
        {"structuredContent": completed},
        {
            "structuredContent": {**completed, "result_ref": report},
            "nested": {"headers": {"X-Private": "private-watch-header"}},
        },
    ])

    @asynccontextmanager
    async def running() -> AsyncIterator[AsyncMCPTaskManager]:
        with closing(SQLiteTaskStore(tmp_path / "tasks.sqlite")) as store:
            manager = AsyncMCPTaskManager(
                store, mcp_call=watch, wakeup_adapter=SessionWakeupAdapter(app.state.memory),
            )
            monkeypatch.setattr(manager, "ensure_started", lambda: None)
            app.state.task_manager = manager
            app.state.task_store = store
            try:
                yield manager
            finally:
                await manager.shutdown()

    async def advance(manager: AsyncMCPTaskManager, row_id: str) -> None:
        # 扫描与 SQLite 领取都读取当前时间，不能只给 run_once 传 now。
        nonlocal now
        row = manager.store.get(user, session, row_id)
        assert row and row["nextCheckAt"] is not None
        now = row["nextCheckAt"]
        await manager.run_once()

    # 复用嵌入模式原有的临时会话库，由 lifespan 关闭并清理临时目录。
    memory = SQLiteMemory(tmp_path / "memory.sqlite")
    app = create_app(
        runtime=runtime_for_engine(AgentEngine(object()), memory=memory),
    )
    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=transport, base_url="http://test",
    ) as client:
        async with running() as manager:
            registry = ToolRegistry([tool])
            registry.add_post_call_observer(LongTaskToolObserver(manager))
            with task_scope(user, session):
                receipt = await registry.execute(tool.name, {}, {tool.name})
            assert receipt.ok and receipt.value["status"] == "SCHEDULED"
            assert "private-" not in receipt.to_json()
            # 结果路由使用 WATCH 行 id，而不是回执中的业务 taskId。
            (task,) = manager.list_tasks(conversation_id=session, kind="WATCH")
            task_id = task["id"]
            url = f"/api/tasks/{task_id}/result"
            queued = await client.get(url)
            assert queued.status_code == 409
            assert queued.json() == {"taskId": task_id, "status": "QUEUED", "terminal": False}
            watch.assert_not_awaited()
            await advance(manager, task_id)
            running_task = manager.store.get(user, session, task_id)
            assert running_task["state"] == "RUNNING" and running_task["stateVersion"] == 1

        async with running() as manager:
            assert await manager.restore() == 1
            await advance(manager, task_id)
            rejected = manager.store.get(user, session, task_id)
            assert "result_ref" in rejected["evidenceRejections"][-1]["missing"]
            assert rejected["stateVersion"] == 1 and not rejected["terminalLockedAt"]
            assert not manager.list_tasks(kind="WAKEUP")
            pending = await client.get(url)
            assert pending.status_code == 409 and pending.json()["terminal"] is False
            assert not app.state.memory.get_messages(session)

            await advance(manager, task_id)
            locked = manager.store.get(user, session, task_id)
            assert locked["lastResult"]["nested"]["headers"]["X-Private"] == "private-watch-header"
            assert locked["proofChain"]["steps"] and verify_proof_chain(locked["proofChain"])
            (wake,) = manager.list_tasks(kind="WAKEUP")
            assert wake["watchTaskId"] == task_id
            await advance(manager, wake["id"])
            result = await client.get(url)
            assert result.status_code == 200
            body = result.json()
            assert body["terminal"] is True and body["terminalState"] == "SUCCEEDED"
            assert body["stateVersion"] == 2 and body["wakeupState"] == "DONE"
            assert body["evidence"]["result_ref"] == report
            assert body["result"]["structuredContent"]["result_ref"] == report
            assert "private-" not in result.text and "headers" not in result.text
            detail = await client.get(f"/api/tasks/{task_id}")
            assert detail.status_code == 200 and "connCtx" not in detail.text
            assert "private-" not in detail.text
            delivered = await client.get(f"/api/sessions/{session}")
            assert delivered.status_code == 200 and "private-" not in delivered.text
            (message,) = delivered.json()["messages"]
            assert message["type"] == "async-task-terminal"
            assert message["watchTaskId"] == task_id
            assert message["wakeupKey"] == body["wakeupKey"]
            assert message["evidence"] == body["evidence"]

        async with running() as manager:
            assert await manager.restore() == 0
            await manager.run_once()
            replay = await client.get(f"/api/sessions/{session}")
            assert replay.json()["messages"] == [message]
            assert (await client.get("/api/sessions/other")).json()["messages"] == []

    await memory.close()

    # 在调度器外核对实际调用，避免模拟器断言被当成 MCP 错误重试。
    submit.assert_awaited_once()
    assert watch.await_count == 3
    for call, version in zip(watch.await_args_list, (0, 1, 1)):
        name, arguments = call.args
        assert name == "get_report_status"
        assert arguments == {
            "reportId": "report-42", "handle": "handle-42", "since_state_version": version,
        }
        assert call.kwargs["fallback_tools"] is None
        assert call.kwargs["timeout_seconds"] > 0
        ctx = call.kwargs["conn_ctx"]
        assert ctx["server"] == "local-reports" and ctx["captured_by"] == "agent"
        assert ctx["called_tool"] == tool.name
