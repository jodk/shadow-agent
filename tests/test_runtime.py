"""Agent Harness 宿主运行时的契约测试。"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from react_agent.config import AppConfig, ModelConfig
from react_agent.harness import PromptComposer, ToolPipeline
from react_agent.runtime import AgentDefinition, AgentManager, AgentRuntime, CapabilityRegistry, RuntimeContext
from react_agent.tools import Tool, ToolRegistry


class FakeTaskManager:
    """记录 Runtime 是否正确恢复和关闭长任务调度器。"""

    def __init__(self) -> None:
        self.restored = 0
        self.shutdowns = 0

    async def restore(self) -> int:
        self.restored += 1
        return 0

    async def shutdown(self) -> None:
        self.shutdowns += 1


class FakeProvider:
    """记录 MCP Provider 的关闭次数。"""

    def __init__(self) -> None:
        self.closed = 0

    async def close(self) -> None:
        self.closed += 1


def make_config() -> AppConfig:
    """构造不需要真实模型请求的最小配置。"""
    return AppConfig.model_validate({
        "models": {
            "active": "default",
            "presets": [{
                "id": "default",
                "name": "默认模型",
                "base_url": "http://example.test",
                "api_key": "x",
                "model": "fake",
            }],
        },
    })


def test_runtime_context_mapping_child_and_unknown_metadata() -> None:
    context = RuntimeContext.from_mapping(
        {
            "user_id": "u1",
            "conversation_id": "c1",
            "variables": {"language": "zh"},
            "trace_id": "trace-1",
        }
    )

    child = context.child(variables={"mode": "test"}, request_id="r1")

    assert context.metadata["trace_id"] == "trace-1"
    assert child.user_id == "u1"
    assert child.request_id == "r1"
    assert child.variables == {"language": "zh", "mode": "test"}
    assert context.request_id == ""


def test_agent_definition_fingerprint_is_safe_metadata() -> None:
    config = make_config()
    definition = AgentDefinition.from_config(
        config,
        config_path=Path("/tmp/config.yaml"),
        base_dir=Path("/tmp"),
        fingerprint="abc123",
    )

    assert definition.name == "react-agent"
    assert definition.fingerprint == "abc123"
    assert definition.metadata["model"] == "fake"


@pytest.mark.asyncio
async def test_agent_runtime_start_stop_are_idempotent() -> None:
    task_manager = FakeTaskManager()
    provider = FakeProvider()
    tools = ToolRegistry()
    built = SimpleNamespace(
        agent=SimpleNamespace(tools=tools),
        task_manager=task_manager,
        task_store=None,
        providers=[provider],
        skills=[],
        prompt_composer=PromptComposer(),
        plugin_registry=None,
    )
    runtime = AgentRuntime(
        built,
        definition=AgentDefinition(name="test"),
        config=make_config(),
        registry=CapabilityRegistry(tools=tools, providers=[provider]),
    )

    await runtime.start()
    await runtime.start()
    await runtime.stop()
    await runtime.stop()

    assert task_manager.restored == 1
    assert task_manager.shutdowns == 1
    assert provider.closed == 1
    assert runtime.health()["stopped"] is True


@pytest.mark.asyncio
async def test_agent_manager_reuses_same_config_and_refreshes_changed_content(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "models:\n  active: default\n  presets:\n    - id: default\n      name: 默认模型\n      base_url: http://example.test\n      api_key: x\n      model: fake\n",
        encoding="utf-8",
    )
    config = make_config()
    builds: list[object] = []
    stopped: list[object] = []

    class FakeRuntime:
        def __init__(self) -> None:
            self.definition = None
            self.started = False
            self._stopped = False

        async def start(self) -> None:
            self.started = True

        async def stop(self) -> None:
            self._stopped = True
            stopped.append(self)

        def health(self) -> dict[str, object]:
            return {"started": self.started, "stopped": self._stopped}

    async def builder(*args: object, **kwargs: object) -> object:
        runtime = FakeRuntime()
        builds.append(runtime)
        return SimpleNamespace(runtime=runtime)

    manager = AgentManager(builder=builder, config_loader=lambda path: config)
    first = await manager.get(config_path)
    second = await manager.get(config_path)
    assert first is second
    assert len(builds) == 1

    config_path.write_text(
        "models:\n  active: default\n  presets:\n    - id: default\n      name: 默认模型\n      base_url: http://example.test\n      api_key: changed\n      model: fake\n",
        encoding="utf-8",
    )
    third = await manager.get(config_path)
    assert third is not first
    assert len(builds) == 2
    assert first in stopped

    await manager.clear()
    assert len(stopped) == 2


def test_capability_registry_snapshot_contains_safe_metadata() -> None:
    async def handler(arguments: dict[str, object]) -> object:
        return arguments

    tools = ToolRegistry(
        [Tool("echo", "回显", {"type": "object"}, handler)],
    )
    registry = CapabilityRegistry(
        tools=tools,
        skills=[],
        providers=[],
        prompt_composer=PromptComposer(),
    )

    snapshot = registry.snapshot()

    assert snapshot["tools"][0]["name"] == "echo"
    assert "handler" not in snapshot["tools"][0]
