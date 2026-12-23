"""请求上下文、能力注册表与单个 Agent 实例的生命周期。"""
from __future__ import annotations

import asyncio
import logging
from contextlib import aclosing, contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, AsyncIterator, Dict, Iterable, Iterator, Mapping, Optional

from ..config import AppConfig
from ..long_tasks.context import task_scope
from ..long_tasks.payload import public_payload as public_data
from ..request_context import request_scope

if TYPE_CHECKING:
    from ..factory import RuntimeAssembly
    from ..memory import SQLiteMemory

logger = logging.getLogger(__name__)


async def close_resources(
    *, task_manager: Any, providers: Iterable[Any], task_store: Any, memory: Any,
    checkpoint_store: Any = None,
) -> None:
    """正常停机和装配回滚共用同一释放顺序；单项失败不能阻止后续释放。"""
    # 先停止可能使用连接、存储和会话的调度器；MCP 按建立连接的逆序退出。
    # 不打印第三方异常正文，避免其中夹带连接地址、请求头或工具参数。
    if task_manager is not None:
        try:
            await task_manager.shutdown()
        except Exception as exc:
            logger.error("long_task_manager_shutdown_failed type=%s", type(exc).__name__)
    for provider in reversed(list(providers)):
        try:
            await provider.close()
        except Exception as exc:
            logger.error("mcp_provider_close_failed type=%s", type(exc).__name__)
    if task_store is not None:
        try:
            task_store.close()
        except Exception as exc:
            logger.error("long_task_store_close_failed type=%s", type(exc).__name__)
    if memory is not None:
        try:
            await memory.close()
        except Exception as exc:
            logger.error("memory_close_failed type=%s", type(exc).__name__)
    if checkpoint_store is not None:
        try:
            await checkpoint_store.close()
        except Exception as exc:
            logger.error("agent_checkpoint_close_failed type=%s", type(exc).__name__)


@dataclass
class RuntimeContext:
    """一次 Agent 请求的统一上下文。

    ``variables`` 允许插件和 Prompt 使用业务变量，``metadata`` 用于诊断信息；
    两者都只在当前请求内流转，不会自动写入长任务结果或模型提示词。
    """

    request_id: str = ""
    user_id: str = "local"
    session_id: str = "default"
    conversation_id: str = "default"
    response_id: str = ""
    variables: Dict[str, Any] = field(default_factory=dict)
    metadata: Dict[str, Any] = field(default_factory=dict)
    selected_skills: list[str] = field(default_factory=list)
    exposed_tools: list[str] = field(default_factory=list)
    permission_mode: Optional[str] = None
    task_id: Optional[str] = None

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any] | None) -> "RuntimeContext":
        """从 API/插件常见的字典形式创建上下文。"""
        data = deepcopy(dict(value or {}))
        known = {
            key: data.pop(key)
            for key in list(data)
            if key in {
                "request_id", "user_id", "session_id", "conversation_id",
                "response_id", "variables", "metadata", "selected_skills",
                "exposed_tools", "task_id",
                "permission_mode",
            }
        }
        known["variables"] = dict(known.get("variables") or {})
        known["metadata"] = dict(known.get("metadata") or {})
        known["selected_skills"] = [str(item) for item in known.get("selected_skills") or []]
        known["exposed_tools"] = [str(item) for item in known.get("exposed_tools") or []]
        # 未知字段进入 metadata，保证外部业务上下文不会被静默丢弃。
        known["metadata"].update(data)
        return cls(**known)

    def to_mapping(self) -> Dict[str, Any]:
        """返回可 JSON 序列化的上下文副本。"""
        return {
            "request_id": self.request_id,
            "user_id": self.user_id,
            "session_id": self.session_id,
            "conversation_id": self.conversation_id,
            "response_id": self.response_id,
            "variables": deepcopy(self.variables),
            "metadata": deepcopy(self.metadata),
            "selected_skills": list(self.selected_skills),
            "exposed_tools": list(self.exposed_tools),
            "task_id": self.task_id,
            "permission_mode": self.permission_mode,
        }

    @contextmanager
    def bind(self) -> Iterator[None]:
        """同时绑定扩展上下文与旧长任务观察器；退出时各自恢复外层值。"""
        with request_scope(self.to_mapping()), task_scope(self.user_id, self.conversation_id):
            yield

    def child(self, **updates: Any) -> "RuntimeContext":
        """复制上下文并覆盖指定字段，避免并发请求共享可变字典。"""
        data = self.to_mapping()
        for key, value in updates.items():
            if key in {"variables", "metadata"}:
                data[key] = {**data[key], **dict(value or {})}
            else:
                data[key] = value
        return RuntimeContext.from_mapping(data)


@dataclass(frozen=True)
class AgentDefinition:
    """描述一个可缓存、可诊断的 Agent 实例。"""

    name: str
    description: str = ""
    config_path: Optional[str] = None
    base_dir: Optional[str] = None
    fingerprint: str = ""
    enabled: bool = True
    metadata: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_config(
        cls,
        config: AppConfig,
        *,
        config_path: Path | None = None,
        base_dir: Path | None = None,
        fingerprint: str = "",
    ) -> "AgentDefinition":
        """从配置生成稳定的 Agent 身份描述。"""
        return cls(
            name=config.runtime.name,
            description=config.runtime.description,
            config_path=str(config_path) if config_path else None,
            base_dir=str(base_dir) if base_dir else None,
            fingerprint=fingerprint,
            enabled=config.runtime.enabled,
            metadata={"model": config.model.model, "max_steps": config.agent.max_steps},
        )


class CapabilityRegistry:
    """把 Tool、Skill、MCP、Prompt 和 Plugin 汇总成统一只读视图。"""

    def __init__(
        self,
        *,
        tools: Any,
        skills: Any = None,
        providers: Iterable[Any] = (),
        prompt_composer: Any = None,
        plugin_registry: Any = None,
    ) -> None:
        self.tools = tools
        self.skills = skills
        self.providers = list(providers)
        self.prompt_composer = prompt_composer
        self.plugin_registry = plugin_registry
        self.revision = 0

    def register_tool(self, tool: Any) -> None:
        """注册一个工具；实际重复检查仍由 ToolRegistry 执行。"""
        self.tools.register(tool)

    def register_skill(self, skill: Any) -> None:
        """把运行时新增 Skill 放入目录，供扩展代码使用。"""
        if self.skills is None:
            self.skills = []
        if skill not in self.skills:
            self.skills.append(skill)

    def register_mcp(self, provider: Any) -> None:
        """登记一个 MCP Provider，便于健康检查和资源关闭。"""
        if provider not in self.providers:
            self.providers.append(provider)

    def register_prompt(self, section: Any) -> None:
        """登记一个 Prompt 分段。"""
        if self.prompt_composer is None:
            raise RuntimeError("当前运行时没有 PromptComposer")
        self.prompt_composer.register(section)

    def list_tools(self) -> list[Any]:
        return list(self.tools.list())

    def list_skills(self) -> list[Any]:
        return list(self.skills or [])

    def list_mcp(self) -> list[Any]:
        return list(self.providers)

    def refresh(self) -> Dict[str, Any]:
        """刷新轻量目录快照，不重连 MCP，也不触碰长任务数据库。"""
        # 完整读取成功才推进版本；任一扩展报错时保留原版本号。
        snapshot = self.snapshot()
        self.revision += 1
        snapshot["revision"] = self.revision
        return snapshot

    def snapshot(self) -> Dict[str, Any]:
        """返回 API/诊断可直接使用的能力快照。"""
        return public_data({
            "revision": self.revision,
            "tools": self.tools.snapshot() if hasattr(self.tools, "snapshot") else [
                {"name": item.name, "description": item.description}
                for item in self.tools.list()
            ],
            "skills": [
                {
                    "name": getattr(item, "name", ""),
                    "description": getattr(item, "description", ""),
                    "tool_names": list(getattr(item, "tool_names", []) or []),
                }
                for item in self.list_skills()
            ],
            "mcp": [
                {
                    "name": getattr(getattr(item, "config", None), "name", None)
                    or getattr(item, "name", None),
                    "connected": bool(getattr(item, "_session", None)),
                }
                for item in self.providers
            ],
            "plugins": self.plugin_registry.snapshot() if self.plugin_registry else [],
            "prompt_sections": sorted(
                getattr(self.prompt_composer, "_sections", {}).keys()
            ) if self.prompt_composer else [],
        })


class AgentRuntime:
    """一个 RuntimeAssembly 的生命周期容器和唯一调用门面。"""

    def __init__(
        self,
        built: "RuntimeAssembly",
        *,
        definition: AgentDefinition,
        config: AppConfig,
        registry: CapabilityRegistry | None = None,
    ) -> None:
        self.built = built
        self.definition = definition
        self.config = config
        self.registry = registry or CapabilityRegistry(
            tools=built.engine.tools,
            skills=built.skills,
            providers=built.providers,
            prompt_composer=built.prompt_composer,
            plugin_registry=built.plugin_registry,
        )
        self.started = False
        self._stopped = False
        self.memory: SQLiteMemory | None = getattr(built, "memory", None)
        self._lifecycle = asyncio.Lock()
        self._stopping = False
        self._active = 0
        self._idle = asyncio.Event()
        self._idle.set()

    @property
    def busy(self) -> bool:
        """包括绕过 HTTP 入口、直接调用 Runtime 的在途流。"""
        return bool(self._active or self._stopping or self._lifecycle.locked())

    async def start(self, *, restore_tasks: bool = True) -> None:
        """幂等启动运行时；候选版本可跳过长任务恢复。"""
        if self._stopping:
            raise RuntimeError("AgentRuntime 已关闭，不能重新启动")
        async with self._lifecycle:
            if self._stopping:
                raise RuntimeError("AgentRuntime 已关闭，不能重新启动")
            if self.started:
                return
            # 工厂已经绑定会话和工具。恢复成功前不得把实例标为可用。
            if (
                restore_tasks
                and self.definition.enabled
                and self.config.runtime.auto_start_long_tasks
                and self.built.task_manager is not None
            ):
                await self.built.task_manager.restore()
            self.started = True
            logger.info("agent_runtime_started name=%s", self.definition.name)

    async def stop(self) -> None:
        """先拒绝新请求，等现有流退出后再释放其依赖；并发关闭只执行一次。"""
        self._stopping = True
        async with self._lifecycle:
            if self._stopped:
                return
            self.started = False
            await self._idle.wait()
            await close_resources(
                task_manager=self.built.task_manager,
                providers=self.registry.list_mcp(),
                task_store=self.built.task_store,
                memory=self.memory,
                checkpoint_store=getattr(self.built, "checkpoint_store", None),
            )
            self._stopped = True
            logger.info("agent_runtime_stopped name=%s", self.definition.name)

    async def refresh(self) -> Dict[str, Any]:
        """刷新能力快照；需要重连 MCP 时应通过 AgentManager 重建实例。"""
        return self.registry.refresh()

    def set_permission_manager(self, manager: Any) -> None:
        """绑定当前应用的审批协调器，权限模式仍由 RuntimeContext 决定。"""
        self.registry.tools.set_permission_manager(manager)

    async def stream(
        self,
        messages: list[Dict[str, Any]],
        *,
        context: RuntimeContext | Mapping[str, Any] | None = None,
        additional_instructions: str = "",
        allowed_tool_names: Optional[set[str]] = None,
    ) -> AsyncIterator[Any]:
        """在统一上下文下执行一轮消息并输出事件。"""
        current = context if isinstance(context, RuntimeContext) else RuntimeContext.from_mapping(context)
        await self.start()
        # 检查和计数之间不让出事件循环，避免 stop 误判空闲并提前释放资源。
        if self._stopping:
            raise RuntimeError("AgentRuntime 已关闭")
        self._active += 1
        self._idle.clear()
        try:
            with current.bind():
                events = self.built.engine.stream(
                    messages,
                    additional_instructions=additional_instructions,
                    allowed_tool_names=allowed_tool_names,
                    checkpoint_thread_id=current.metadata.get("checkpoint_thread_id"),
                    checkpoint_resume=bool(
                        current.metadata.get("checkpoint_resume", False)
                    ),
                    checkpoint_owner={
                        "user_id": current.user_id,
                        "session_id": current.session_id,
                        "conversation_id": current.conversation_id,
                    },
                )
                async with aclosing(events):
                    async for event in events:
                        yield event
        finally:
            self._active -= 1
            if not self._active:
                self._idle.set()

    async def run(
        self,
        messages: list[Dict[str, Any]],
        *,
        context: RuntimeContext | Mapping[str, Any] | None = None,
        additional_instructions: str = "",
        allowed_tool_names: Optional[set[str]] = None,
    ) -> str:
        """在统一上下文下返回最终文本。"""
        answer = ""
        events = self.stream(
            messages,
            context=context,
            additional_instructions=additional_instructions,
            allowed_tool_names=allowed_tool_names,
        )
        # 收到 error 事件会提前终止迭代，必须在原请求上下文中关闭生成器。
        async with aclosing(events):
            async for event in events:
                if event.type == "assistant_completed":
                    answer = event.data["content"]
                elif event.type == "error":
                    raise RuntimeError(event.data["message"])
        return answer

    def health(self) -> Dict[str, Any]:
        """返回不包含密钥、Prompt 正文和用户消息的健康信息。"""
        return {
            "name": self.definition.name,
            "fingerprint": self.definition.fingerprint,
            "started": self.started and not self._stopping,
            "revision": self.registry.revision,
            "memory": self.memory is not None and not self._stopped,
            "stopped": self._stopped,
            "long_tasks": self.built.task_manager is not None,
            "providers": len(self.registry.providers),
            "tools": len(self.registry.tools.list()),
        }

    def snapshot(self) -> Dict[str, Any]:
        """返回运行时、能力和长任务配置的安全快照。"""
        return {
            "definition": {
                "name": self.definition.name,
                "description": self.definition.description,
                "config_path": self.definition.config_path,
                "base_dir": self.definition.base_dir,
                "fingerprint": self.definition.fingerprint,
                "enabled": self.definition.enabled,
            },
            "health": self.health(),
            "capabilities": self.registry.snapshot(),
            "long_tasks": self.config.long_tasks.model_dump(exclude={"db_path", "conn_ctx_ttl_seconds"}),
        }
