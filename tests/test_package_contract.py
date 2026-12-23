"""分包后，应用和插件仍可只依赖公开入口。"""

from inspect import Parameter, iscoroutinefunction, signature
from typing import get_type_hints

import react_agent
from react_agent.api import create_app
from react_agent.config import AppConfig, load_config
from react_agent.factory import RuntimeAssembly, assemble_runtime, build_runtime
from react_agent.harness import Plugin, PromptSection
from react_agent.memory import MemoryHit, SQLiteMemory, reciprocal_rank_fusion
from react_agent.runtime import AgentDefinition, AgentManager, AgentRuntime, RuntimeContext
from react_agent.tools import Tool, tool


def test_root_exports_and_entry_points():
    exports = [AgentDefinition, AgentManager, AgentRuntime, AppConfig,
               RuntimeContext, load_config]
    assert react_agent.__all__ == [obj.__name__ for obj in exports]
    assert all(getattr(react_agent, obj.__name__) is obj for obj in exports)
    assert get_type_hints(create_app)["runtime"] == AgentRuntime | None
    assert get_type_hints(RuntimeAssembly)["memory"] == SQLiteMemory | None

    for build, result in ((assemble_runtime, RuntimeAssembly), (build_runtime, AgentRuntime)):
        assert iscoroutinefunction(build) and get_type_hints(build)["return"] is result
        params = signature(build).parameters
        assert list(params) == [
            "config", "base_dir", "memory_path", "capability_vector_store", "memory_vector_store",
        ]
        for param in list(params.values())[2:]:
            assert param.kind == Parameter.KEYWORD_ONLY and param.default is None


def test_plugin_and_memory_imports():
    @tool
    def echo(text: str) -> str:
        return text

    plugin = Plugin("demo", tools=[echo], prompt_sections=[PromptSection("hint", "提示")])
    assert isinstance(plugin.tools[0], Tool)
    hit = MemoryHit(1, {"content": "消息"}, 1.0, "keyword")
    assert reciprocal_rank_fusion([[hit]])[0].message == hit.message
