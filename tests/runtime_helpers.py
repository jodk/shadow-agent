from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from react_agent.config import AppConfig
from react_agent.runtime import AgentDefinition, AgentRuntime, CapabilityRegistry


def runtime_for_engine(engine, memory=None, config: AppConfig | None = None) -> AgentRuntime:
    config = config or AppConfig.model_validate({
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
    built = SimpleNamespace(
        engine=engine,
        providers=[],
        skills=[],
        capability_router=None,
        capability_catalog=None,
        task_manager=None,
        task_store=None,
        wakeup_adapter=None,
        plugin_registry=None,
        prompt_composer=engine.prompt_composer,
        memory=memory,
    )
    registry = CapabilityRegistry(
        tools=engine.tools,
        skills=[],
        providers=[],
        prompt_composer=engine.prompt_composer,
        plugin_registry=None,
    )
    return AgentRuntime(
        built,
        definition=AgentDefinition(name="test", base_dir=str(Path.cwd())),
        config=config,
        registry=registry,
    )


def runtime_for_stream(streamer, tools, memory, config: AppConfig | None = None):
    config = config or AppConfig.model_validate({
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
    engine = SimpleNamespace(
        tools=tools,
        prompt_composer=SimpleNamespace(),
        stream=streamer,
        model=None,
    )
    registry = SimpleNamespace(
        list_tools=lambda: tools.list(),
        tools=tools,
    )
    built = SimpleNamespace(
        engine=engine,
        providers=[],
        skills=[],
        capability_router=None,
        task_manager=None,
        task_store=None,
        wakeup_adapter=None,
        capability_catalog=None,
        prompt_composer=None,
        plugin_registry=None,
    )

    class StreamRuntime:
        def __init__(self):
            self.config = config
            self.memory = memory
            self.registry = registry
            self.built = built

        def set_permission_manager(self, manager):
            tools.set_permission_manager(manager)

        async def start(self):
            return None

        async def stop(self):
            return None

        def health(self):
            return {"started": True, "stopped": False, "long_tasks": False,
                    "providers": 0, "tools": len(tools.list()), "revision": 0,
                    "memory": True, "name": "test", "fingerprint": ""}

        def stream(self, messages, **kwargs):
            context = kwargs.pop("context", None)

            async def bound():
                if context is None:
                    async for event in streamer(messages, **kwargs):
                        yield event
                    return
                with context.bind():
                    async for event in streamer(messages, **kwargs):
                        yield event

            return bound()

    return StreamRuntime()
