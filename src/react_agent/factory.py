"""应用装配层：创建模型、工具、Skill 与 Runtime，并在装配失败时回收资源。"""
from __future__ import annotations

import importlib
import importlib.util
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, List, Optional

from .agent import AgentEngine
from .agent.checkpoint import AgentCheckpointStore
from .config import AppConfig, LongTasksConfig, MCPServerConfig
from .harness import (
    HookManager,
    Plugin,
    PluginRegistry,
    PromptComposer,
    PromptSection,
    ToolPipeline,
)
from .long_tasks.manager import AsyncMCPTaskManager
from .long_tasks.observer import LongTaskToolObserver
from .long_tasks.store import SQLiteTaskStore
from .long_tasks.wakeup import SessionWakeupAdapter
from .memory import SQLiteMemory
from .memory.vector_store import ChromaVectorStore
from .model import OpenAICompatibleClient
from .runtime import AgentDefinition, AgentRuntime, CapabilityRegistry, close_resources
from .runtime.capabilities import CapabilityCatalog, CapabilityRouter
from .skills import LoadedSkill, SkillLoader
from .tools import ToolRegistry
from .tools.mcp import MCPToolProvider
from .tools.rest import load_rest_tools


logger = logging.getLogger(__name__)


@dataclass
class RuntimeAssembly:
    """完整应用装配结果。

    把这些对象放在一个结果对象里，API 和 CLI 可以共享完全相同的工具、
    Skill 和能力路由配置，避免两个入口各自实现一套容易漂移的逻辑。
    """

    # dataclass 让装配结果像一个有名字的容器，比长元组更容易阅读。
    engine: AgentEngine
    providers: List[MCPToolProvider]
    skills: List[LoadedSkill]
    capability_catalog: CapabilityCatalog
    capability_router: CapabilityRouter
    long_tasks_config: Optional[LongTasksConfig] = None
    task_store: Any = None
    checkpoint_store: Any = None
    task_manager: Any = None
    wakeup_adapter: Any = None
    plugin_registry: Optional[PluginRegistry] = None
    prompt_composer: Optional[PromptComposer] = None
    hooks: Optional[HookManager] = None
    definition: Optional[AgentDefinition] = None
    registry: Optional[CapabilityRegistry] = None
    runtime: Optional[AgentRuntime] = None
    _closed: bool = False
    # 兼容调用方可读取同一个 Memory；绑定 Runtime 后只由 Runtime 负责关闭。
    memory: SQLiteMemory | None = None

    async def start(self) -> None:
        """启动统一运行时。"""
        if self._closed:
            raise RuntimeError("RuntimeAssembly 已关闭")
        try:
            if self.runtime is not None:
                await self.runtime.start()
            elif self.task_manager is not None:
                await self.task_manager.restore()
        except BaseException:
            await self.close()
            raise

    async def close(self) -> None:
        """幂等关闭装配资源。"""
        if self.runtime is not None:
            await self.runtime.stop()
        elif not self._closed:
            self._closed = True
            await close_resources(
                task_manager=self.task_manager, providers=self.providers,
                task_store=self.task_store, memory=self.memory,
                checkpoint_store=self.checkpoint_store,
            )
        self._closed = True

    def snapshot(self) -> dict[str, Any]:
        """返回运行时能力快照，不包含密钥和可执行对象。"""
        if self.runtime is not None:
            return self.runtime.snapshot()
        return {
            "tools": len(self.engine.tools.list()),
            "providers": len(self.providers),
            "long_tasks": self.task_manager is not None,
        }


async def assemble_runtime(
    config: AppConfig,
    base_dir: Path,
    *,
    # * 后面的参数只能按名称传入，避免路径和向量库参数传反。
    memory_path: Path | None = None,
    capability_vector_store: ChromaVectorStore | None = None,
    memory_vector_store: ChromaVectorStore | None = None,
) -> RuntimeAssembly:
    """创建完整 Runtime 装配结果、Skill 能力目录和能力路由。

    ``memory_path`` 和向量库由 API 在创建共享 embedding 模型后传入。
    没有传入向量库时仍然会建立 SQLite/BM25 能力索引，适合 CLI 或无向量环境。
    """
    hooks = HookManager()
    pipeline = ToolPipeline()
    prompt_composer = PromptComposer()
    plugin_registry = PluginRegistry(isolate=True)
    # 模块导入本身可能启动进程或执行代码，必须先排除禁用项。
    disabled = set(config.harness.disabled_modules)
    _load_plugins(
        [name for name in config.harness.plugin_modules if name not in disabled],
        base_dir=base_dir,
        registry=plugin_registry,
    )
    if config.harness.enabled_plugins:
        plugin_registry.enable_only(config.harness.enabled_plugins)
    plugin_extensions = plugin_registry.configure(
        prompt=prompt_composer,
        middleware=pipeline,
        hooks=hooks,
    )
    # 旧分段可能省略名称。沿用管理台按配置下标补名的规则，不受插件贡献数影响。
    for index, item in enumerate(config.harness.prompt_sections):
        prompt_composer.register(
            PromptSection(
                name=str(item.get("name") or f"config-{index}"),
                content=str(item.get("content") or ""),
                order=int(item.get("order", 0)),
                scope=str(item.get("scope", "global")),
                requires_tools=bool(item.get("requires_tools", False)),
            )
        )
    registry = ToolRegistry(pipeline=pipeline, hooks=hooks)
    for item in plugin_extensions.get("tools", []):
        registry.register(item)
    # 相对路径以 config.yaml 所在目录为基准，而不是进程当前目录。
    # map(Path, ...) 逐个转换路径；列表推导式再根据是否绝对路径拼接 base_dir。
    skill_dirs = [
        path if path.is_absolute() else base_dir / path
        for path in map(Path, config.skills.directories)
    ]
    # 插件 Skill 目录与主配置使用相同的相对路径规则。
    skill_dirs.extend(
        path if path.is_absolute() else base_dir / path
        for path in map(Path, plugin_extensions["skills"])
    )
    skills = SkillLoader(skill_dirs, inline=config.skills.inline).load()
    logger.info(
        "skills_loaded directory_count=%d tool_count=%d skill_count=%d",
        len(skill_dirs),
        len(skills.tools),
        len(skills.skills),
    )
    # Skill、REST、MCP 虽然来源不同，最终都注册进同一个 Registry。
    for item in skills.tools:
        registry.register(item)

    for configured_path in config.tools.rest.files:
        path = Path(configured_path)
        if not path.is_absolute():
            path = base_dir / path
        rest_tools = load_rest_tools(path)
        logger.info("rest_tools_loaded path=%s tool_count=%d", path, len(rest_tools))
        for item in rest_tools:
            registry.register(item)

    # providers 保存应用关闭时需要释放的 MCP 资源。
    providers: list[MCPToolProvider] = []
    configured_servers = list(config.tools.mcp_servers)
    for raw_server in plugin_extensions["mcp"]:
        configured_servers.append(
            raw_server
            if isinstance(raw_server, MCPServerConfig)
            else MCPServerConfig.model_validate(raw_server)
        )
    # 插件与主配置遵循同一启停规则。开始联网前检查冲突，避免误用同名连接。
    configured_servers = [server for server in configured_servers if server.enabled]
    if len({server.name for server in configured_servers}) != len(configured_servers):
        raise ValueError("已启用的 MCP 服务名称不能重复")
    task_store = None
    checkpoint_store = None
    task_manager = None
    memory = None
    wakeup_adapter = None
    try:
        for server in configured_servers:
            provider = MCPToolProvider(server)
            # connect 本身也可能在创建子进程后失败，必须在首次 await 前登记。
            providers.append(provider)
            logger.info(
                "mcp_connection_started server=%s transport=%s",
                server.name,
                server.transport,
            )
            mcp_tools = await provider.connect()
            logger.info(
                "mcp_connection_completed server=%s tool_count=%d",
                server.name,
                len(mcp_tools),
            )
            for item in mcp_tools:
                registry.register(item)
            provider.bind_registry(registry)
            if provider.server_instructions:
                prompt_composer.register(
                    PromptSection(
                        name=f"mcp:{server.name}:instructions",
                        content=provider.server_instructions,
                        order=50,
                    )
                )

        logger.info(
            "agent_built tool_count=%d system_prompt_length=%d",
            len(registry.list()),
            len(config.agent.system_prompt),
        )
        checkpoint_path = Path(config.agent.checkpoint_db)
        if not checkpoint_path.is_absolute():
            checkpoint_path = base_dir / checkpoint_path
        checkpoint_store = AgentCheckpointStore(checkpoint_path)
        checkpointer = await checkpoint_store.start()
        engine = AgentEngine(
            model=OpenAICompatibleClient(config.model),
            tools=registry,
            system_prompt=config.agent.system_prompt,
            max_steps=config.agent.max_steps,
            max_plan_steps=config.agent.max_plan_steps,
            prompt_composer=prompt_composer,
            hooks=hooks,
            checkpointer=checkpointer,
        )
        memory_path = memory_path or base_dir / config.agent.memory_db
        memory = SQLiteMemory(
            memory_path, vector_store=memory_vector_store, vector_workers=config.agent.vector_workers,
        )

        # ---- MCP 异步长任务固化调度 ----
        long_tasks_config = config.long_tasks
        if long_tasks_config.enabled:
            db_path = Path(long_tasks_config.db_path)
            if not db_path.is_absolute():
                db_path = base_dir / db_path
            task_store = SQLiteTaskStore(db_path)
            # 先绑定会话再允许恢复；只有显式开启时，投递适配器才持有模型。
            wakeup_adapter = SessionWakeupAdapter(
                memory, model=engine.model if long_tasks_config.wakeup.invoke_model else None,
            )
            task_manager = AsyncMCPTaskManager(
                store=task_store,
                wakeup_adapter=wakeup_adapter,
                lease_seconds=long_tasks_config.lease_seconds,
                scan_interval_seconds=long_tasks_config.scan_interval_seconds,
                call_timeout_seconds=long_tasks_config.call_timeout_seconds,
                tools={item.name: item for item in registry.list()},
            )
            observer = LongTaskToolObserver(
                task_manager,
                fixability_threshold=long_tasks_config.fixability_threshold,
                conn_ctx_ttl_seconds=long_tasks_config.conn_ctx_ttl_seconds,
                wakeup_config=long_tasks_config.wakeup,
            )
            registry.add_post_call_observer(observer)
            for observer_extension in plugin_extensions.get("long_task_observers", []):
                registry.add_post_call_observer(observer_extension)
            logger.info(
                "long_tasks_initialized db_path=%s threshold=%s",
                db_path,
                long_tasks_config.fixability_threshold,
            )

        capability_catalog = CapabilityCatalog(
            memory_path,
            skills.skills,
            registry,
            vector_store=capability_vector_store,
        )
        capability_router = CapabilityRouter(capability_catalog, registry, config.agent)
        # 用关键字参数构造 dataclass，可读性高于依赖字段顺序。
        built = RuntimeAssembly(
            engine=engine,
            memory=memory,
            providers=providers,
            skills=skills.skills,
            capability_catalog=capability_catalog,
            capability_router=capability_router,
            long_tasks_config=long_tasks_config,
            task_store=task_store,
            checkpoint_store=checkpoint_store,
            task_manager=task_manager,
            wakeup_adapter=wakeup_adapter,
            plugin_registry=plugin_registry,
            prompt_composer=prompt_composer,
            hooks=hooks,
        )
        definition = AgentDefinition.from_config(config, base_dir=base_dir)
        capability_registry = CapabilityRegistry(
            tools=registry,
            skills=skills.skills,
            providers=providers,
            prompt_composer=prompt_composer,
            plugin_registry=plugin_registry,
        )
        runtime = AgentRuntime(
            built,
            definition=definition,
            config=config,
            registry=capability_registry,
        )
        built.definition = definition
        built.registry = capability_registry
        built.runtime = runtime
        return built
    except BaseException:
        # 包括连接中途取消和装配后段的索引/插件异常。只有完整返回后才转移所有权。
        await close_resources(
            task_manager=task_manager, providers=providers, task_store=task_store,
            memory=memory, checkpoint_store=checkpoint_store,
        )
        raise


async def build_runtime(
    config: AppConfig,
    base_dir: Path,
    *,
    memory_path: Path | None = None,
    capability_vector_store: ChromaVectorStore | None = None,
    memory_vector_store: ChromaVectorStore | None = None,
) -> AgentRuntime:
    """构建并启动一个宿主 Runtime。"""
    built = await assemble_runtime(
        config,
        base_dir,
        memory_path=memory_path,
        capability_vector_store=capability_vector_store,
        memory_vector_store=memory_vector_store,
    )
    if built.runtime is None:  # pragma: no cover - 防御未来替换 Builder
        await built.close()
        raise RuntimeError("assemble_runtime 未创建 AgentRuntime")
    await built.start()
    return built.runtime


def _load_plugins(
    module_names: List[str],
    *,
    base_dir: Path,
    registry: PluginRegistry,
) -> None:
    """加载配置列出的插件模块。

    模块可以导出 ``PLUGIN``、``create_plugin()`` 或 ``register(registry)``；
    这样既支持简单声明式插件，也支持需要初始化逻辑的插件。
    """
    for raw_name in module_names:
        name = str(raw_name)
        module = None
        path = Path(name)
        if path.suffix == ".py":
            resolved = path if path.is_absolute() else base_dir / path
            spec = importlib.util.spec_from_file_location(
                f"react_agent_plugin_{resolved.stem}", resolved
            )
            if spec is None or spec.loader is None:
                raise RuntimeError(f"无法加载插件模块: {resolved}")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        else:
            module = importlib.import_module(name)
        register = getattr(module, "register", None)
        if callable(register):
            register(registry)
            continue
        plugin = getattr(module, "PLUGIN", None)
        if plugin is None:
            creator = getattr(module, "create_plugin", None)
            plugin = creator() if callable(creator) else None
        if not isinstance(plugin, Plugin):
            raise TypeError(
                f"插件 {name} 必须导出 PLUGIN、create_plugin() 或 register(registry)"
            )
        registry.register(plugin)
