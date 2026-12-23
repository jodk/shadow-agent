"""Runtime 控制面：并发装配、切换回滚、会话归属及请求排空。"""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncIterator
from unittest.mock import AsyncMock, Mock

import pytest

from react_agent import cli, factory
from react_agent.config import AppConfig, MCPServerConfig
from react_agent.events import AgentEvent
from react_agent.long_tasks.context import current_task_context
from react_agent.long_tasks.store import SQLiteTaskStore
from react_agent.request_context import current_request_context
from react_agent.runtime import AgentManager


@pytest.fixture
def config() -> AppConfig:
    """不用向量服务、真实凭据或外部模型。"""
    return AppConfig.model_validate({
        "models": {
            "active": "default",
            "presets": [{
                "id": "default",
                "name": "默认模型",
                "base_url": "http://example.test",
                "api_key": "fake",
                "model": "fake",
            }],
        },
        "agent": {"vector_enabled": False},
        "logging": {"file": None},
    })


async def test_single_build_and_atomic_replacement(tmp_path: Path, config: AppConfig) -> None:
    """同路径并发只装配一次；候选启动失败只关闭候选，不影响在线版本。"""
    path = tmp_path / "agent.yaml"
    path.write_text("first")
    events: list[str] = []

    async def build(*args: Any) -> SimpleNamespace:
        version = path.read_text()
        events.append(f"build:{version}")
        await asyncio.sleep(0)

        async def start() -> None:
            events.append(f"start:{version}")
            if version == "bad":
                raise ValueError("restore")

        async def stop() -> None:
            events.append(f"stop:{version}")

        runtime = SimpleNamespace(start=start, stop=stop, health=lambda: {"version": version})
        return SimpleNamespace(runtime=runtime)

    manager = AgentManager(build, config_loader=lambda _: config)
    first, *others = await asyncio.gather(*(manager.get(path) for _ in range(8)))
    assert all(runtime is first for runtime in others)
    assert events.count("build:first") == 1
    config.runtime.refresh_on_change = False
    path.write_text("bad")
    assert await manager.get(path) is first
    with pytest.raises(ValueError, match="restore"):
        await manager.get(path, refresh=True)
    assert events[-1] == "stop:bad" and "stop:first" not in events
    assert manager.list() == [{"version": "first"}]
    path.write_text("next")
    assert await manager.get(path, refresh=True) is not first
    assert events[-2:] == ["start:next", "stop:first"]
    await asyncio.gather(manager.drop(path), manager.clear())
    assert events.count("stop:next") == 1 and not manager.list()


async def test_pinned_runtime_ignores_incomplete_config(tmp_path: Path, config: AppConfig) -> None:
    """关闭自动刷新后，配置更新过程中的不完整文件不能干扰在线实例。"""
    config.runtime.refresh_on_change = False
    path = tmp_path / "agent.yaml"
    path.write_text(config.model_dump_json())
    manager = AgentManager()
    runtime = await manager.get(path)
    try:
        path.write_text("{}")
        assert await manager.get(path) is runtime
        with pytest.raises(ValueError):
            await manager.get(path, refresh=True)
        assert await manager.get(path) is runtime
    finally:
        await manager.clear()


@pytest.mark.parametrize("invoke", [False, True])
async def test_memory_bound_before_restore_and_closed_once(
    tmp_path: Path, config: AppConfig, invoke: bool,
) -> None:
    config.long_tasks.wakeup.invoke_model = invoke
    built = await factory.assemble_runtime(config, tmp_path)
    runtime = built.runtime
    assert runtime is not None
    assert built.wakeup_adapter.memory is runtime.memory is built.memory
    assert built.wakeup_adapter.model is (built.engine.model if invoke else None)
    built.memory.close = AsyncMock(wraps=built.memory.close)

    # 让恢复实际挂起，覆盖其他 start 在第一次 restore 完成之前到达的情况。
    async def restore() -> None:
        await asyncio.sleep(0)

    built.task_manager.restore = AsyncMock(side_effect=restore)
    # 轻量刷新只生成快照；修改返回值不影响目录，也不能提前启动调度。
    snapshot = await runtime.refresh()
    snapshot["tools"].append({"name": "local-copy"})
    assert not runtime.snapshot()["capabilities"]["tools"]
    built.task_manager.restore.assert_not_awaited()
    await asyncio.gather(runtime.start(), built.start(), runtime.start())
    built.task_manager.restore.assert_awaited_once()
    await asyncio.gather(built.close(), runtime.stop(), built.close())
    built.memory.close.assert_awaited_once()
    with pytest.raises(RuntimeError, match="关闭"):
        await runtime.run([])


async def test_runtime_drain_and_context(tmp_path: Path, config: AppConfig) -> None:
    """关闭拒绝新请求，但保留已有流使用的资源和独立上下文。"""
    config.long_tasks.enabled = False
    runtime = await factory.build_runtime(config, tmp_path)
    entered, release = asyncio.Event(), asyncio.Event()

    async def stream(*args: Any, **kwargs: Any) -> AsyncIterator[AgentEvent]:
        entered.set()
        await release.wait()
        assert current_task_context()["conversation_id"] == "c"
        yield AgentEvent("assistant_completed", {"content": current_request_context()["request_id"]})

    runtime.built.engine.stream = stream
    running = asyncio.create_task(runtime.run([], context={"conversation_id": "c", "request_id": "r"}))
    await entered.wait()
    stopping = asyncio.create_task(runtime.stop())
    await asyncio.sleep(0)
    assert not stopping.done()
    with pytest.raises(RuntimeError):
        await asyncio.wait_for(runtime.run([]), timeout=1)
    release.set()
    assert await running == "r"
    await asyncio.wait_for(stopping, timeout=1)
    assert not current_request_context() and not current_task_context()


async def test_factory_rolls_back_late_failure(
    tmp_path: Path, config: AppConfig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """连接成功后能力目录仍可能失败；即使某个关闭报错也要继续回收。"""
    config.tools.mcp_servers = [MCPServerConfig(name="fake")]
    provider = Mock(
        server_instructions="", connect=AsyncMock(return_value=[]),
        close=AsyncMock(side_effect=RuntimeError("close")),
    )
    manager, store, memory = Mock(shutdown=AsyncMock()), Mock(), Mock(close=AsyncMock())
    for name, value in [
        ("MCPToolProvider", provider), ("AsyncMCPTaskManager", manager),
        ("SQLiteTaskStore", store), ("SQLiteMemory", memory),
    ]:
        monkeypatch.setattr(factory, name, Mock(return_value=value))
    monkeypatch.setattr(factory, "CapabilityCatalog", Mock(side_effect=ValueError("catalog")))
    with pytest.raises(ValueError, match="catalog"):
        await factory.assemble_runtime(config, tmp_path)
    manager.shutdown.assert_awaited_once()
    provider.close.assert_awaited_once()
    store.close.assert_called_once()
    memory.close.assert_awaited_once()


async def test_cli_queries_do_not_restore(
    tmp_path: Path, config: AppConfig, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "agent.yaml"
    path.write_text(config.model_dump_json())
    store = SQLiteTaskStore(tmp_path / config.long_tasks.db_path)
    store.upsert("u", "c", {"id": "query-test", "connCtx": {"headers": {"key": "private"}}})
    store.close()
    restore = AsyncMock(side_effect=AssertionError("查询不能启动调度"))
    monkeypatch.setattr(factory.AsyncMCPTaskManager, "restore", restore)
    await cli._tasks(path)
    output = capsys.readouterr().out
    assert "query-test" in output and "private" not in output
    assert not (tmp_path / config.agent.memory_db).exists()
    await cli._tools(path)
    assert not (tmp_path / config.agent.memory_db).exists()
    restore.assert_not_awaited()
