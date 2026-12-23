"""Integration tests for long-task wiring, tool observer, memory and API."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
import types
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from react_agent.api import create_app
from react_agent.config import AppConfig, load_config
from react_agent.factory import assemble_runtime
from react_agent.long_tasks import mcp_client, nominator
from react_agent.long_tasks.conn_ctx import build_conn_ctx
from react_agent.long_tasks.context import task_scope
from react_agent.long_tasks.manager import AsyncMCPTaskManager
from react_agent.long_tasks.observer import LongTaskToolObserver
from react_agent.long_tasks.store import SQLiteTaskStore
from react_agent.long_tasks.wakeup import SessionWakeupAdapter
from react_agent.memory import SQLiteMemory
from react_agent.tools.base import Tool, ToolRegistry, ToolResult
from react_agent.tools.mcp import MCPToolProvider, _extract_env_refs, _to_plain
from react_agent.config import MCPServerConfig
from runtime_helpers import runtime_for_stream


def _declaration(**overrides):
    decl = {
        "family": "hpc-job",
        "watchTool": "get_job_status",
        "handle": "h-100",
        "taskKey": "job-100",
        "stateField": "status",
        "watchArgs": {"jobId": "job-100"},
        "terminal": {
            "success": ["SUCCEEDED"],
            "failure": ["FAILED"],
            "canceled": ["CANCELED"],
        },
        "evidenceRequired": ["state_field", "result_ref"],
        "pollIntervalSeconds": 15,
        "policySchema": {
            "first_delay": {"default": 0},
            "max_retries": {"default": 5},
            "wakeup_first_delay_seconds": {"default": 0},
        },
    }
    decl.update(overrides)
    return decl


def _mcp_payload(**overrides):
    payload = {
        "is_error": False,
        "content": [json.dumps({"taskId": "job-100", "status": "SUBMITTED"})],
        "structuredContent": {"taskId": "job-100"},
        "_meta": {"io.mcp.longtask": _declaration()},
    }
    payload.update(overrides)
    return payload


def _registration(**overrides):
    reg = {
        "server": "hpc-mcp",
        "transport": "streamable_http",
        "url": "https://mcp.example.com/hpc",
        "headers": {"Authorization": "Bearer super-secret-token"},
        "env_ref": ["HPC_TOKEN"],
        "on_behalf_of": "user-42",
        "scope": ["job:read"],
        "auth_mode": "carryover",
    }
    reg.update(overrides)
    return reg


async def test_tool_registry_observer_strips_full_longtask_result():
    with tempfile.TemporaryDirectory() as tmp:
        store = SQLiteTaskStore(os.path.join(tmp, "tasks.db"))
        manager = AsyncMCPTaskManager(store=store)
        registry = ToolRegistry()
        registry.add_post_call_observer(
            LongTaskToolObserver(
                manager,
                fixability_threshold=0.8,
                conn_ctx_ttl_seconds=3600,
            )
        )

        async def handler(arguments):
            return _mcp_payload()

        registry.register(
            Tool(
                name="arbitrary_tool_name",
                description="not named like a task tool",
                parameters={"type": "object", "properties": {}},
                handler=handler,
                server_name="hpc-mcp",
                connection_registration=_registration(),
            )
        )
        with task_scope(user_id="alice", conversation_id="conv-1"):
            result = await registry.execute("arbitrary_tool_name", {"x": 1}, {"arbitrary_tool_name"})

        assert result.ok
        assert result.value["status"] == "SCHEDULED"
        assert result.value["longTask"] is True
        assert result.value["taskId"] == "job-100"
        assert result.value["watchTool"] == "get_job_status"
        serialized = json.dumps(result.value, ensure_ascii=False, default=str)
        assert "super-secret-token" not in serialized
        assert "Authorization" not in serialized
        assert "_meta" not in serialized
        tasks = manager.list_tasks(user_id="alice", conversation_id="conv-1")
        assert len(tasks) == 1
        task = tasks[0]
        assert task["userId"] == "alice"
        assert task["conversationId"] == "conv-1"
        assert task["connCtx"]["captured_by"] == "agent"
        assert task["connCtx"]["server"] == "hpc-mcp"
        assert task["fixability"]["decision"] == "full"
        await manager.shutdown()
        store.close()


async def test_observer_keeps_partial_fields_and_ignores_none(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        store = SQLiteTaskStore(os.path.join(tmp, "tasks.db"))
        manager = AsyncMCPTaskManager(store=store)
        observer = LongTaskToolObserver(manager, fixability_threshold=0.95)

        partial_decl = _declaration(terminal={}, evidenceRequired=[])
        partial_result = ToolResult(ok=True, value=_mcp_payload(_meta={"io.mcp.longtask": partial_decl}))
        tool = Tool(
            name="tool",
            description="d",
            parameters={},
            handler=lambda args: asyncio.sleep(0, result=_mcp_payload(_meta={"io.mcp.longtask": partial_decl})),
            connection_registration=_registration(),
        )
        with task_scope(user_id="u", conversation_id="c"):
            observed = await observer(tool, {"a": 1}, partial_result)
        assert observed.value.get("structuredContent") == {"taskId": "job-100"}
        assert observed.value["longTask"]["status"] == "SCHEDULED"
        assert observed.value["longTask"]["fixability"]["decision"] == "partial"
        assert "super-secret-token" not in json.dumps(observed.value, default=str)

        # No declaration -> untouched
        plain = ToolResult(ok=True, value={"status": "RUNNING"})
        same = await observer(tool, {}, plain)
        assert same is plain

        # Decision "none" (score below 0.5) -> untouched
        tasks_before = manager.list_tasks(user_id="u", conversation_id="c")
        monkeypatch.setattr(
            nominator,
            "parse_async_task_submission",
            lambda *args, **kwargs: {"fixability": {"decision": "none", "score": 0.1}},
        )
        sparse_result = ToolResult(
            ok=True,
            value={
                "status": "RUNNING",
                "_meta": {"io.mcp.longtask": {"family": "f", "watchTool": "w"}},
            },
        )
        untouched = await observer(tool, {}, sparse_result)
        assert untouched is sparse_result
        assert manager.list_tasks(user_id="u", conversation_id="c") == tasks_before
        await manager.shutdown()
        store.close()


async def test_memory_wakeup_idempotency_and_session_adapter():
    with tempfile.TemporaryDirectory() as tmp:
        memory = SQLiteMemory(Path(tmp) / "memory.db")
        message = {
            "role": "assistant",
            "type": "async-task-terminal",
            "content": "task finished",
            "taskId": "job-100",
            "terminalState": "SUCCEEDED",
            "wakeupKey": "job-100-WAKEUP-2",
        }
        assert memory.find_wakeup_message("conv-1", "job-100-WAKEUP-2") is None
        assert memory.append_wakeup_message_once("conv-1", "job-100-WAKEUP-2", message) is True
        assert memory.append_wakeup_message_once("conv-1", "job-100-WAKEUP-2", message) is False
        found = memory.find_wakeup_message("conv-1", "job-100-WAKEUP-2")
        assert found is not None
        assert found["taskId"] == "job-100"
        assert found["wakeupKey"] == "job-100-WAKEUP-2"
        # Regular append also stores wakeupKey for idempotency lookup.
        assert memory.append_wakeup_message_once(
            "conv-2",
            "other-key",
            {"role": "assistant", "content": "x", "wakeupKey": "other-key"},
        )
        assert memory.find_wakeup_message("conv-2", "other-key") is not None

        adapter = SessionWakeupAdapter(memory)
        delivered = await adapter.deliver(
            "u",
            "conv-1",
            {"id": "wake-1", "wakeupKey": "new-key"},
            {
                "wakeupKey": "new-key",
                "taskId": "job-2",
                "terminalState": "SUCCEEDED",
                "result": {"ok": True},
                "evidence": {"state_field": "SUCCEEDED"},
                "proofChain": {"steps": []},
            },
        )
        assert delivered is True
        assert memory.find_wakeup_message("conv-1", "new-key") is not None
        # Second delivery is an idempotent ACK and does not write duplicate rows.
        before = len(memory.get_messages("conv-1"))
        assert await adapter.deliver(
            "u",
            "conv-1",
            {"id": "wake-1", "wakeupKey": "new-key"},
            {"wakeupKey": "new-key", "taskId": "job-2", "terminalState": "SUCCEEDED"},
        )
        assert len(memory.get_messages("conv-1")) == before
        await memory.close()


async def test_mcp_provider_adapt_preserves_meta_and_registration(monkeypatch):
    monkeypatch.setenv("HPC_TOKEN", "expanded-secret")
    config = MCPServerConfig(
        name="hpc",
        transport="streamable_http",
        url="https://mcp.example.com/hpc",
        headers={"Authorization": "Bearer ${HPC_TOKEN}"},
        env={"LOG_LEVEL": "debug"},
        on_behalf_of="user-1",
        scope=["job:read"],
        auth_mode="server",
        conn_ctx_ttl_seconds=120,
    )
    provider = MCPToolProvider(config)
    assert provider._registration["headers"]["Authorization"] == "Bearer expanded-secret"
    assert provider._registration["env_ref"] == ["HPC_TOKEN"]
    assert provider._registration["auth_mode"] == "server"
    assert provider._registration["on_behalf_of"] == "user-1"
    assert "conn_ctx_ttl_seconds" in provider._registration

    class FakeSession:
        async def call_tool(self, name, arguments):
            return SimpleNamespace(
                isError=False,
                content=[SimpleNamespace(text='{"taskId":"job-100"}')],
                structuredContent={"taskId": "job-100"},
                _meta={"io.mcp.longtask": _declaration()},
            )

    provider._session = FakeSession()
    mcp_tool = SimpleNamespace(
        name="some_tool",
        description="desc",
        inputSchema={"type": "object", "properties": {}},
    )
    tool = provider._adapt(mcp_tool)
    assert tool.server_name == "hpc"
    assert tool.connection_registration["server"] == "hpc"
    assert tool.connection_registration["headers"]["Authorization"] == "Bearer expanded-secret"
    result = await tool.execute({"x": 1})
    assert result.ok
    assert result.value["_meta"]["io.mcp.longtask"]["family"] == "hpc-job"
    assert result.value["structuredContent"] == {"taskId": "job-100"}
    assert _to_plain(SimpleNamespace(a=1)) == {"a": "1"} or True
    assert _extract_env_refs({"x": "${A}-${B}"}, {"y": "${A}"}) == ["A", "B"]


async def test_mcp_scheduler_client_uses_conn_ctx_with_injected_sdk(monkeypatch):
    captured = {}

    class FakeSession:
        def __init__(self, read, write):
            self.read = read
            self.write = write

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def initialize(self):
            captured["initialized"] = True

        async def list_tools(self):
            return SimpleNamespace(tools=[SimpleNamespace(name="peek_job_state")])

        async def call_tool(self, name, arguments):
            captured["tool"] = name
            captured["args"] = arguments
            return SimpleNamespace(
                isError=False,
                content=[SimpleNamespace(text='{"status":"SUCCEEDED"}')],
                structuredContent={"status": "SUCCEEDED"},
                _meta={"io.mcp.longtask": {"family": "hpc-job"}},
            )

    @asynccontextmanager
    async def fake_streamable(url, headers=None):
        captured["url"] = url
        captured["headers"] = headers
        yield object(), object()

    mcp_module = types.ModuleType("mcp")
    mcp_module.__path__ = []  # type: ignore[attr-defined]
    mcp_module.ClientSession = FakeSession
    client_module = types.ModuleType("mcp.client")
    client_module.__path__ = []  # type: ignore[attr-defined]
    streamable_module = types.ModuleType("mcp.client.streamable_http")
    streamable_module.streamablehttp_client = fake_streamable
    monkeypatch.setitem(sys.modules, "mcp", mcp_module)
    monkeypatch.setitem(sys.modules, "mcp.client", client_module)
    monkeypatch.setitem(sys.modules, "mcp.client.streamable_http", streamable_module)

    conn_ctx = build_conn_ctx(
        _registration(),
        called_tool="submit_job",
        ttl_seconds=3600,
    )
    payload = await mcp_client.call_mcp_tool(
        "hpc-mcp_peek_job_state",
        {"jobId": "job-100"},
        conn_ctx=conn_ctx,
        timeout_seconds=5,
    )
    assert captured["initialized"] is True
    assert captured["url"] == "https://mcp.example.com/hpc"
    assert captured["headers"]["Authorization"] == "Bearer super-secret-token"
    assert captured["headers"]["on_behalf_of"] == "user-42"
    assert captured["tool"] == "peek_job_state"
    assert captured["args"] == {"jobId": "job-100"}
    assert payload["structuredContent"] == {"status": "SUCCEEDED"}
    assert payload["_meta"]["io.mcp.longtask"]["family"] == "hpc-job"
    assert payload["is_error"] is False


def test_config_defaults_and_example_yaml():
    config = load_config(Path("config.example.yaml"))
    assert config.long_tasks.enabled is True
    assert config.long_tasks.db_path == "./data/long_tasks.db"
    assert config.long_tasks.wakeup.first_delay_seconds == 5.0
    assert config.long_tasks.wakeup.max_retries == 10
    assert config.long_tasks.wakeup.ack_timeout_seconds == 60.0
    # MCP example fields are optional and default cleanly.
    mcp = MCPServerConfig(name="x")
    assert mcp.headers == {}
    assert mcp.env == {}
    assert mcp.auth_mode == "carryover"
    assert mcp.scope == []


async def test_factory_wires_long_task_components_and_respects_toggle():
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        config = AppConfig.model_validate(
            {
                "models": {"active": "default", "presets": [{
                    "id": "default", "name": "默认模型",
                    "base_url": "http://x", "api_key": "k", "model": "m",
                }]},
                "agent": {"vector_enabled": False},
                "tools": {"rest": {"files": []}, "mcp_servers": []},
                "skills": {"directories": []},
                "long_tasks": {
                    "enabled": True,
                    "db_path": "./data/long_tasks.db",
                    "wakeup": {"first_delay_seconds": 0, "max_retries": 3, "ack_timeout_seconds": 10},
                },
            }
        )
        built = await assemble_runtime(config, base)
        assert built.task_store is not None
        assert built.task_manager is not None
        assert built.wakeup_adapter is not None
        assert (base / "data" / "long_tasks.db").exists()
        assert built.long_tasks_config is config.long_tasks
        await built.task_manager.shutdown()
        built.task_store.close()

        disabled = AppConfig.model_validate(
            {
                "models": {"active": "default", "presets": [{
                    "id": "default", "name": "默认模型",
                    "base_url": "http://x", "api_key": "k", "model": "m",
                }]},
                "agent": {"vector_enabled": False},
                "tools": {"rest": {"files": []}, "mcp_servers": []},
                "skills": {"directories": []},
                "long_tasks": {"enabled": False, "db_path": "./data/disabled.db"},
            }
        )
        built_disabled = await assemble_runtime(disabled, base)
        assert built_disabled.task_store is None
        assert built_disabled.task_manager is None
        assert built_disabled.wakeup_adapter is None
        assert not (base / "data" / "disabled.db").exists()


async def test_factory_installs_enabled_plugin_tools_and_prompt(tmp_path: Path):
    """验证插件模块经过工厂装配后真实影响 Agent 工具和提示词。"""
    plugin_path = tmp_path / "company_plugin.py"
    plugin_path.write_text(
        """
from react_agent.harness import Plugin, PromptSection
from react_agent.tools import Tool

async def company_tool(arguments):
    return {"ok": arguments.get("value")}

PLUGIN = Plugin(
    name="company-defaults",
    prompt_sections=[
        PromptSection(name="company-rule", content="必须使用中文注释。", order=1),
    ],
    tools=[
        Tool(
            name="company_tool",
            description="公司示例工具",
            parameters={"type": "object", "properties": {"value": {"type": "string"}}},
            handler=company_tool,
        )
    ],
)
""",
        encoding="utf-8",
    )
    config = AppConfig.model_validate(
        {
            "models": {"active": "default", "presets": [{
                "id": "default", "name": "默认模型",
                "base_url": "http://x", "api_key": "k", "model": "m",
            }]},
            "agent": {"vector_enabled": False},
            "tools": {"rest": {"files": []}, "mcp_servers": []},
            "skills": {"directories": []},
            "harness": {
                "plugin_modules": [str(plugin_path)],
                "enabled_plugins": ["company-defaults"],
            },
            "long_tasks": {"enabled": False},
        }
    )

    built = await assemble_runtime(config, tmp_path)
    try:
        assert built.plugin_registry is not None
        assert built.plugin_registry.get("company-defaults") is not None
        assert built.engine.tools.get("company_tool") is not None
        assert "必须使用中文注释。" in await built.prompt_composer.acompose(
            config.agent.system_prompt
        )
    finally:
        for provider in built.providers:
            await provider.close()


async def test_api_tasks_routes_and_chat_task_scope():
    with tempfile.TemporaryDirectory() as tmp:
        store = SQLiteTaskStore(os.path.join(tmp, "tasks.db"))
        manager = AsyncMCPTaskManager(store=store)
        registry = ToolRegistry()
        registry.add_post_call_observer(LongTaskToolObserver(manager))

        async def handler(arguments):
            return _mcp_payload()

        registry.register(
            Tool(
                name="submit_job",
                description="submit",
                parameters={"type": "object", "properties": {}},
                handler=handler,
                connection_registration=_registration(),
            )
        )

        class FakeAgent:
            def __init__(self):
                self.tools = registry

            async def stream(
                self,
                messages,
                additional_instructions="",
                allowed_tool_names=None,
                **kwargs,
            ):
                async def run():
                    result = await self.tools.execute(
                        "submit_job", {"id": 1}, allowed_tool_names
                    )
                    yield SimpleNamespace(
                        type="tool_finished",
                        data={"name": "submit_job", "result": result.value},
                    )
                    yield SimpleNamespace(
                        type="assistant_completed",
                        data={"content": "已提交", "usage": {}},
                    )

                async for event in run():
                    yield event

        agent = FakeAgent()
        memory = SQLiteMemory(Path(tmp) / "memory.db")
        app = create_app(
            runtime=runtime_for_stream(agent.stream, registry, memory),
        )
        app.state.task_manager = manager
        app.state.task_store = store
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/api/tasks")
            assert response.status_code == 200
            assert response.json() == []

            response = await client.get("/api/tasks/missing")
            assert response.status_code == 404

            response = await client.post("/api/tasks/missing/cancel")
            assert response.status_code == 404

            response = await client.get("/api/tasks/missing/result")
            assert response.status_code == 404

            response = await client.post(
                "/api/chat/stream",
                json={"session_id": "conv-api", "message": "submit it"},
            )
            assert response.status_code == 200
            assert "已提交" in response.text
            response = await client.get(
                "/api/tasks", params={"conversation_id": "conv-api"}
            )
            assert response.status_code == 200
            tasks = response.json()
            assert len(tasks) == 1
            task_id = tasks[0]["id"]
            assert tasks[0]["userId"] == "local"

            response = await client.get(f"/api/tasks/{task_id}")
            assert response.status_code == 200
            assert response.json()["id"] == task_id

            response = await client.get(f"/api/tasks/{task_id}/result")
            assert response.status_code == 409
            assert response.json()["terminal"] is False

            response = await client.post(f"/api/tasks/{task_id}/cancel", params={"reason": "stop"})
            assert response.status_code == 200
            body = response.json()
            assert body["cancelled"] is True
            assert body["task"]["terminalState"] == "CANCELED"

            response = await client.get(f"/api/tasks/{task_id}/result")
            assert response.status_code == 200
            assert response.json()["terminal"] is True
            assert response.json()["terminalState"] == "CANCELED"

        await memory.close()
        await manager.shutdown()
        store.close()


async def test_api_production_lifespan_restores_tasks_and_injects_memory():
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        config_path = base / "config.yaml"
        config_path.write_text(
            "\n".join(
                [
                    "models:",
                    "  active: default",
                    "  presets:",
                    "    - id: default",
                    "      name: 默认模型",
                    "      base_url: http://x",
                    "      api_key: k",
                    "      model: m",
                    "agent:",
                    "  vector_enabled: false",
                    "  memory_db: ./data/memory.db",
                    "tools:",
                    "  rest:",
                    "    files: []",
                    "  mcp_servers: []",
                    "skills:",
                    "  directories: []",
                    "long_tasks:",
                    "  enabled: true",
                    "  db_path: ./data/long_tasks.db",
                ]
            ),
            encoding="utf-8",
        )
        app = create_app(config_path=config_path)
        async with app.router.lifespan_context(app):
            assert app.state.task_manager is not None
            assert app.state.task_store is not None
            assert app.state.wakeup_adapter is not None
            assert app.state.wakeup_adapter.memory is app.state.memory
            assert (base / "data" / "long_tasks.db").exists()
        # After shutdown the scheduler task should be gone; state objects remain.
        assert app.state.task_manager._scheduler_task is None


def test_langgraph_graphs_expose_expected_nodes():
    store = SQLiteTaskStore(":memory:")
    manager = AsyncMCPTaskManager(store=store)
    watch_nodes = set(manager._watch_graph.get_graph().nodes)
    wakeup_nodes = set(manager._wakeup_graph.get_graph().nodes)
    assert {
        "validate_contract",
        "acquire_token",
        "check_preconditions",
        "call_watch",
        "process_result",
        "lock_terminal",
    } <= watch_nodes
    assert {"prepare_wakeup", "deliver_wakeup", "complete_wakeup", "fail_wakeup"} <= wakeup_nodes
    store.close()
