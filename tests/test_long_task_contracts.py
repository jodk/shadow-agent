"""冻结拆包前的长任务入口、候选、旧仓库回调与事务边界。"""
from __future__ import annotations

import sqlite3
import subprocess
import sys
from contextlib import closing
from inspect import Parameter, iscoroutinefunction, signature
from pathlib import Path
from typing import Any
from unittest.mock import ANY, AsyncMock, Mock, create_autospec

import pytest

import react_agent.long_tasks as tasks
from react_agent.long_tasks import manager, nominator, store
from react_agent.long_tasks.payload import sha256_hex


def test_lazy_exports() -> None:
    # 父包自身可能已加载 LangGraph；只检查长任务模块和提名新增的依赖。
    script = """
import sys
import react_agent.long_tasks as tasks
assert tasks.__all__ == ['AsyncMCPTaskManager', 'AsyncTaskStore', 'SQLiteTaskStore',
                         'parse_async_task_submission', 'parse_submission']
assert not set(tasks.__all__).intersection(vars(tasks))
before = set(sys.modules)
assert 'react_agent.long_tasks.nominator' not in before
assert tasks.parse_submission is tasks.parse_async_task_submission
for name in ('manager', 'store', 'graph', 'mcp_client', 'wakeup'):
    assert 'react_agent.long_tasks.' + name not in sys.modules
assert not (set(sys.modules) - before) & {'mcp', 'react_agent.api', 'react_agent.factory'}
"""
    subprocess.run([sys.executable, "-B", "-c", script],
                   cwd=Path(tasks.__file__).resolve().parents[1], check=True)


def test_public_contracts() -> None:
    assert tasks.AsyncMCPTaskManager is manager.AsyncMCPTaskManager
    assert tasks.AsyncTaskStore is store.AsyncTaskStore
    assert tasks.SQLiteTaskStore is store.SQLiteTaskStore
    assert tasks.parse_submission is manager.parse_async_task_submission is nominator.parse_submission
    assert manager.TerminalTaskCallback and "DONE" in store.TERMINAL_STATES
    assert store.validate_user_id("u") == "u" and store.validate_conversation_id("c") == "c"
    assert store.watch_paused({"state": "NEEDS_HUMAN"}) and not store.task_deadline_passed({}, 0)
    assert callable(nominator.settings_env)
    assert iscoroutinefunction(manager.AsyncMCPTaskManager.register)
    for entry, names in (
        (tasks.AsyncMCPTaskManager, "store wakeup_adapter terminal_callback owner lease_seconds "
         "scan_interval_seconds call_timeout_seconds mcp_call tools"),
        (tasks.parse_submission, "result submit_tool submit_args conn_ctx on_behalf_of now "
         "semantic_veto isolatable_semantics fixability_threshold conn_ctx_ttl_seconds strict_legacy"),
    ):
        params = signature(entry).parameters
        assert list(params) == names.split()
        assert all(p.kind == Parameter.KEYWORD_ONLY for p in list(params.values())[1:])
    assert signature(tasks.parse_submission).parameters["strict_legacy"].default is False


@pytest.mark.parametrize(("result", "digest"), [
    ({"taskId": "job", "monitorTool": "poll", "statusField": "phase"},
     "ec15412c65ec568f59626107ffa4068c70d84fa71e3b78d3135c7b093056f101"),
    ({"_meta": {"io.mcp.longtask": {
        "family": "jobs", "taskKey": "job", "watchTool": "poll", "stateField": "phase",
    }}}, "de05c37bd571957fdc9f1fb3a71e0be7a301791db0c73a96fd1959cb86c6206e"),
])
def test_submission_snapshot(
    result: dict[str, Any], digest: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ASYNC_TASK_WAKEUP_FIRST_DELAY_SECONDS", raising=False)
    task = tasks.parse_submission(result, submit_tool="submit", now=1000, strict_legacy=True)
    assert task and task["id"]
    del task["id"]
    assert sha256_hex(task) == digest


@pytest.mark.parametrize(("lock", "notify"), [
    (None, True), ({"locked": True}, True), ({"locked": True, "wakeup": {"id": "w"}}, False),
    ({"locked": False, "duplicate": True}, False), ({"locked": False, "reason": "lease_conflict"}, False),
])
async def test_legacy_store_callback(lock: dict[str, Any] | None, notify: bool) -> None:
    # 用不支持的版本触发本地终态，不访问 MCP。旧签名不接收 SQLite 专属参数。
    task = {"id": "t", "userId": "u", "conversationId": "c", "specVersion": "unsupported"}

    class LegacyStore(tasks.AsyncTaskStore):
        upsert = Mock()
        get = Mock(return_value=task)
        list = Mock(return_value=[task])
        update = Mock()
        find_by_dedup_key = Mock(return_value=None)
        claim = create_autospec(tasks.AsyncTaskStore.claim, return_value=task)
        complete = create_autospec(tasks.AsyncTaskStore.complete)

    if lock is not None:
        LegacyStore.lock_terminal_and_derive_wakeup = create_autospec(
            tasks.AsyncTaskStore.lock_terminal_and_derive_wakeup, return_value=lock,
        )
    db = LegacyStore()
    callback = Mock(return_value=None) if lock is None else AsyncMock()
    runtime = tasks.AsyncMCPTaskManager(db, terminal_callback=callback, owner="owner")
    await runtime.run_once()
    await runtime.shutdown()
    db.claim.assert_called_once_with(db, "u", "c", "t", "owner", 90.0)
    if lock is not None:
        db.lock_terminal_and_derive_wakeup.assert_called_once()
        db.update.assert_not_called()
        assert callback.await_count == int(notify)
    else:
        db.update.assert_called_once()
        task = db.update.call_args.args[2]
        assert task["terminalState"] == "FAILED" and task["executionToken"]["state"] == "RELEASED"
    if notify:
        callback.assert_called_once_with("u", "c", task, "FAILED", ANY)
        assert callback.call_args.args[-1]["error"]["code"] == "contract_version_mismatch"
    else:
        callback.assert_not_called()


@pytest.mark.parametrize("trigger", [
    # 审计写入原本是尽力而为，须由 SQLite 主动回滚；父行写入失败则由仓库回滚。
    "INSERT ON task_events WHEN NEW.event_type = 'terminal_locked' BEGIN SELECT RAISE(ROLLBACK, 'event'); END",
    "UPDATE ON tasks WHEN NEW.terminal_locked_at IS NOT NULL BEGIN SELECT RAISE(ABORT, 'watch'); END",
])
def test_terminal_derivation_rolls_back(trigger: str) -> None:
    with closing(tasks.SQLiteTaskStore(":memory:")) as db:
        db.upsert("u", "c", {"id": "t", "state": "PENDING"})
        before = db.list()
        db._conn.execute(f"CREATE TEMP TRIGGER interrupt BEFORE {trigger}")
        with pytest.raises(sqlite3.DatabaseError):
            db.lock_terminal_and_derive_wakeup(
                "u", "c", "t", owner="owner", terminal_state="DONE", state_version=1,
                evidence={}, proof_chain={}, result={},
            )
        assert db.list() == before
