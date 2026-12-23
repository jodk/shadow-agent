"""只通过临时 SQLite 和本地 ASGI 验证健康检查、会话及任务脱敏。"""
import json
from pathlib import Path
from typing import Any, AsyncIterator
from unittest.mock import AsyncMock

import httpx
import pytest

from react_agent.api import create_app
from react_agent.events import AgentEvent
from react_agent.long_tasks.manager import AsyncMCPTaskManager
from react_agent.request_context import current_request_context


@pytest.fixture
def config_path(tmp_path: Path) -> Path:
    path = tmp_path / "agent.yaml"
    path.write_text("""
models: {active: default, presets: [{id: default, name: 默认模型, base_url: 'http://example.test', api_key: private-key, model: fake}]}
agent: {vector_enabled: false, system_prompt: private-prompt}
runtime: {auto_start_long_tasks: false, description: private-description}
logging: {file: null}
""", encoding="utf-8")
    return path


async def test_health_and_task_views_are_read_only_and_redacted(
    config_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    restore = AsyncMock(side_effect=AssertionError("查询不能恢复任务"))
    monkeypatch.setattr(AsyncMCPTaskManager, "restore", restore)
    app = create_app(config_path=config_path)
    async with app.router.lifespan_context(app):
        store = app.state.task_store
        task = {
            "id": "job", "state": "SUCCEEDED", "terminalState": "SUCCEEDED",
            "connCtx": {"headers": {"X-Test": "private-connection"}},
            "contract": {"connCtxSummary": {"server": "private-server"}},
            "lastResult": {
                "items": [{"conn_ctx": "private-nested", "value": 42}],
                "text": json.dumps(json.dumps({
                    "connection_registration": {"url": "private-url"},
                    "connectionContext": {"address": "private-address"},
                    "connCtx": {"env": "private-env"},
                    "executionToken": "private-token",
                    "answer": 7,
                })),
            },
            "evidence": {"api_key": "private-evidence"},
            "proofChain": [{"Authorization": "private-proof"}],
        }
        store.upsert("u", "c", task)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            health = await client.get("/health")
            assert health.status_code == 200 and health.json()["started"] is True
            assert "private-" not in health.text and str(config_path.parent) not in health.text
            assert "capabilities" not in health.text
            for method, route in [
                ("GET", ""), ("GET", "/job"), ("POST", "/job/cancel"), ("GET", "/job/result"),
            ]:
                response = await client.request(method, "/api/tasks" + route)
                assert response.status_code == 200
                assert "private-" not in response.text and "connCtx" not in response.text
                assert "42" in response.text
            # 结果既要去掉私有字段，也要保留原来的两层 JSON 文本协议。
            assert json.loads(json.loads(response.json()["result"]["text"])) == {"answer": 7}
            assert store.get("u", "c", "job")["connCtx"] == task["connCtx"]
            assert app.state.task_manager._scheduler_task is None
            restore.assert_not_awaited()


async def test_api_uses_runtime_stream_and_shared_memory(config_path: Path) -> None:
    """即便正文恰好是合法 JSON，聊天原文和增量也不能被当作工具结果重写。"""
    app = create_app(config_path=config_path)
    text = '  {\n "token": "原文",  "x":1\n}  '
    async with app.router.lifespan_context(app):
        runtime = app.state.runtime
        assert runtime.memory is app.state.memory is app.state.wakeup_adapter.memory
        runtime.memory.close = AsyncMock(wraps=runtime.memory.close)

        async def stream(*args: Any, **kwargs: Any) -> AsyncIterator[AgentEvent]:
            current = current_request_context()
            assert current["session_id"] == current["conversation_id"] == "demo"
            yield AgentEvent("tool_finished", {"value": '{"connCtx":"private-data","x":1}'})
            yield AgentEvent("assistant_delta", {"content": text})
            yield AgentEvent("assistant_completed", {"content": text})

        runtime.built.engine.stream = stream
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post("/api/chat/stream", json={"session_id": "demo", "message": text})
            assert "private-data" not in response.text
            events = {
                frame.splitlines()[0].removeprefix("event: "):
                json.loads(frame.splitlines()[1].removeprefix("data: "))
                for frame in response.text.strip().split("\n\n")
            }
            assert json.loads(events["tool_finished"]["value"]) == {"x": 1}
            for name in ("assistant_delta", "assistant_completed", "done"):
                assert events[name]["content"] == text
            runtime.memory.append_message("demo", {
                "role": "assistant", "type": "async-task-terminal", "content": "任务结束",
                "result": '{"connCtx":"private-connection","x":1}',
            })
            session = await client.get("/api/sessions/demo")
            assert "private-connection" not in session.text
            assert [msg["content"] for msg in session.json()["messages"]] == [text, text, "任务结束"]
    runtime.memory.close.assert_awaited_once()
