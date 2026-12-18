"""Agent Harness 扩展层。

本模块提供提示词分段、Hook、工具中间件和插件注册能力。所有扩展都是可选的，
没有注册扩展时，Agent 仍保持原有的调用方式和结果格式。
"""
from __future__ import annotations

import asyncio
import inspect
import re
from copy import copy
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional

from .request_context import current_request_context

Handler = Callable[..., Any]


async def _maybe_await(value: Any) -> Any:
    """统一等待同步返回值和协程返回值。"""
    return await value if inspect.isawaitable(value) else value


class HookManager:
    """按优先级管理事件监听器，并支持瀑布式修改事件数据。"""

    def __init__(self) -> None:
        self._handlers: Dict[str, List[tuple[int, Handler]]] = {}

    def on(self, event: str, handler: Handler, *, priority: int = 0) -> Handler:
        handlers = self._handlers.setdefault(event, [])
        handlers.append((priority, handler))
        handlers.sort(key=lambda item: item[0], reverse=True)
        return handler

    def off(self, event: str, handler: Handler) -> None:
        self._handlers[event] = [item for item in self._handlers.get(event, []) if item[1] is not handler]

    async def emit(self, event: str, *args: Any, **kwargs: Any) -> List[Any]:
        """广播事件并返回各监听器产生的结果列表。"""
        results: List[Any] = []
        for _, handler in list(self._handlers.get(event, [])):
            value = await _maybe_await(_call_handler(handler, *args, **kwargs))
            if value is not None:
                results.append(value)
        return results

    async def waterfall(self, event: str, payload: Any = None, *args: Any, **kwargs: Any) -> Any:
        """按顺序执行监听器，每个监听器都可替换传给下一个的值。"""
        result = payload
        for _, handler in list(self._handlers.get(event, [])):
            value = await _maybe_await(_call_handler(handler, result, *args, **kwargs))
            if value is not None:
                result = value
        return result

    def handlers(self, event: str) -> List[Handler]:
        return [handler for _, handler in self._handlers.get(event, [])]

    def clear(self) -> None:
        """清空所有 Hook，供运行时重新装配插件。"""
        self._handlers.clear()


def _call_handler(handler: Handler, *args: Any, **kwargs: Any) -> Any:
    """兼容接收一个 payload 或零参数的旧式 Hook。"""
    # 只能在调用前判断参数是否匹配。监听器可能已写入数据库才抛 TypeError，
    # 捕获业务异常后改用零参数重试，会重复执行前面的副作用。
    if args or kwargs:
        try:
            signature = inspect.signature(handler)
        except (TypeError, ValueError):
            return handler(*args, **kwargs)
        try:
            signature.bind(*args, **kwargs)
        except TypeError as mismatch:
            try:
                signature.bind()
            except TypeError:
                raise mismatch
            return handler()
    return handler(*args, **kwargs)


@dataclass
class PromptSection:
    """可排序、可插值、可按工具条件显示的一段提示词。"""

    name: str
    content: Any
    order: int = 0
    scope: str = "global"
    requires_tools: bool = False
    enabled: Any = True
    append: bool = True
    condition: Optional[Handler] = None
    tools: Optional[Iterable[str]] = None

    def __post_init__(self) -> None:
        self.tools = set(self.tools or [])

    async def render(self, variables: Mapping[str, Any]) -> str:
        value = self.content(variables) if callable(self.content) else self.content
        value = await _maybe_await(value)
        return self._interpolate(value, variables)

    @staticmethod
    def _interpolate(value: Any, variables: Mapping[str, Any]) -> str:
        """缺失值按空字符串处理，保留合法的 0 和 False。"""
        def lookup(match: re.Match) -> str:
            current: Any = variables
            for part in match.group(1).strip().split("."):
                current = current.get(part, "") if isinstance(current, Mapping) else getattr(current, part, "")
            return "" if current is None else str(current)

        return re.sub(r"\{\{\s*([^{}]+?)\s*\}\}", lookup, str(value or "")).strip()

    def render_sync(self, variables: Mapping[str, Any]) -> str:
        """同步渲染静态分段；动态协程分段由 ``acompose`` 处理。"""
        if callable(self.content):
            value = self.content(variables)
        else:
            value = self.content
        if inspect.isawaitable(value):
            raise RuntimeError("提示词包含异步分段，请使用 await PromptComposer.acompose()")
        return self._interpolate(value, variables)


class PromptComposer:
    """组装基础提示词和可扩展分段。"""

    def __init__(self, sections: Optional[Iterable[PromptSection]] = None) -> None:
        self._sections: Dict[str, PromptSection] = {}
        self._overrides: Dict[tuple[str, str], Any] = {}
        self._appends: Dict[tuple[str, str], List[Any]] = {}
        for section in sections or []:
            self.register(section)

    def register(self, section: PromptSection) -> None:
        if section.name in self._sections and self._sections[section.name] is not section:
            raise ValueError(f"PromptSection already registered: {section.name}")
        self._sections[section.name] = section

    def unregister(self, name: str) -> None:
        self._sections.pop(name, None)

    def clear(self) -> None:
        """清空提示词分段及其覆盖关系。"""
        self._sections.clear()
        self._overrides.clear()
        self._appends.clear()

    def override(self, name: str, content: Any, *, scope: str = "global") -> "PromptComposer":
        self._overrides[(scope, name)] = content
        return self

    def append(self, name: str, content: Any, *, scope: str = "global") -> "PromptComposer":
        self._appends.setdefault((scope, name), []).append(content)
        return self

    append_section = append

    def compose(self, *args: Any, **kwargs: Any) -> Any:
        """同步组装提示词；异步动态分段请使用 ``acompose``。"""
        if args and isinstance(args[0], Mapping):
            variables = dict(args[0])
            base_prompt = str(kwargs.pop("base_prompt", ""))
        else:
            base_prompt = str(args[0] if args else kwargs.pop("base_prompt", ""))
            variables = dict(kwargs.pop("variables", {}) or {})
        tools = list(kwargs.pop("tools", kwargs.pop("exposed_tool_names", []) or []))
        return self._compose_sync(
            base_prompt,
            variables=variables,
            tools=tools,
            additional_instructions=kwargs.pop("additional_instructions", ""),
            persona_prefix=kwargs.pop("persona_prefix", ""),
            persona_suffix=kwargs.pop("persona_suffix", ""),
            scope=kwargs.pop("scope", "global"),
        )

    async def acompose(self, *args: Any, **kwargs: Any) -> str:
        if args and isinstance(args[0], Mapping):
            variables = dict(args[0])
            base_prompt = str(kwargs.pop("base_prompt", ""))
        else:
            base_prompt = str(args[0] if args else kwargs.pop("base_prompt", ""))
            variables = dict(kwargs.pop("variables", {}) or {})
        tools = list(kwargs.pop("tools", kwargs.pop("exposed_tool_names", []) or []))
        return await self._compose_async(
            base_prompt,
            variables=variables,
            tools=tools,
            additional_instructions=kwargs.pop("additional_instructions", ""),
            persona_prefix=kwargs.pop("persona_prefix", ""),
            persona_suffix=kwargs.pop("persona_suffix", ""),
            scope=kwargs.pop("scope", "global"),
        )

    def _variables(self, variables: Mapping[str, Any], tools: List[str]) -> Dict[str, Any]:
        result = dict(variables)
        result.setdefault("tools", ", ".join(tools))
        result.setdefault("exposed_tools", tools)
        result.setdefault("tool_count", len(tools))
        result.setdefault("has_tools", bool(tools))
        return result

    def _active_sections(self, variables: Mapping[str, Any], tools: List[str], scope: str) -> List[PromptSection]:
        active = []
        # 与管理台预览共用排序约定。优先级相同时按名称的 Unicode 码点升序。
        for section in sorted(self._sections.values(), key=lambda item: (item.order, item.name)):
            if section.scope not in {"global", scope}:
                continue
            if section.requires_tools and not tools:
                continue
            if section.tools and not section.tools.issubset(set(tools)):
                continue
            if section.condition is not None and not bool(section.condition(variables)):
                continue
            if callable(section.enabled) and not bool(section.enabled(variables)):
                continue
            if not callable(section.enabled) and not section.enabled:
                continue
            active.append(section)
        return active

    def _section_content(self, section: PromptSection, scope: str) -> List[Any]:
        content = self._overrides.get((scope, section.name), self._overrides.get(("global", section.name), section.content))
        appends = list(self._appends.get(("global", section.name), []))
        if scope != "global":
            appends.extend(self._appends.get((scope, section.name), []))
        return [content, *appends]

    def _compose_sync(self, base_prompt: str, *, variables: Dict[str, Any], tools: List[str], additional_instructions: str, persona_prefix: str, persona_suffix: str, scope: str) -> str:
        values = self._variables(variables, tools)
        chunks = [item.strip() for item in (persona_prefix, base_prompt) if item and item.strip()]
        for section in self._active_sections(values, tools, scope):
            for content in self._section_content(section, scope):
                if inspect.isawaitable(content) or inspect.iscoroutinefunction(content):
                    raise RuntimeError("提示词包含异步分段，请使用 await PromptComposer.acompose()")
                text = PromptSection(section.name, content).render_sync(values)
                if text:
                    chunks.append(text)
        if additional_instructions.strip():
            chunks.append("本轮相关 Skill 说明如下。只有在与当前问题相关时才参考：\n\n" + additional_instructions.strip())
        if persona_suffix.strip():
            chunks.append(persona_suffix.strip())
        return "\n\n".join(chunks)

    async def _compose_async(self, base_prompt: str, *, variables: Dict[str, Any], tools: List[str], additional_instructions: str, persona_prefix: str, persona_suffix: str, scope: str) -> str:
        values = self._variables(variables, tools)
        chunks = [item.strip() for item in (persona_prefix, base_prompt) if item and item.strip()]
        for section in self._active_sections(values, tools, scope):
            for content in self._section_content(section, scope):
                text = await PromptSection(section.name, content).render(values)
                if text:
                    chunks.append(text)
        if additional_instructions.strip():
            chunks.append("本轮相关 Skill 说明如下。只有在与当前问题相关时才参考：\n\n" + additional_instructions.strip())
        if persona_suffix.strip():
            chunks.append(persona_suffix.strip())
        return "\n\n".join(chunks)


@dataclass
class ToolContext:
    tool: Any
    arguments: Dict[str, Any]
    metadata: Dict[str, Any] = field(default_factory=dict)
    blocked: bool = False
    block_reason: str = ""
    append_context: List[str] = field(default_factory=list)
    # 请求信息只供本次中间件链使用，不混入工具实参或返回给模型。
    request_context: Dict[str, Any] = field(default_factory=current_request_context)


@dataclass
class MiddlewareDecision:
    """pre 中间件的阻断或参数修改结果。"""
    blocked: bool = False
    reason: str = ""
    arguments: Optional[Dict[str, Any]] = None
    result: Any = None


@dataclass
class ToolMiddleware:
    """支持 pre/post/execute 三种形式的工具中间件。"""
    name: str = "middleware"
    pre: Optional[Handler] = None
    post: Optional[Handler] = None
    execute: Optional[Handler] = None
    pre_execute: Optional[Handler] = None
    post_execute: Optional[Handler] = None
    timeout_seconds: Optional[float] = None
    timeout: Optional[float] = None
    retries: int = 0
    retry_delay_seconds: float = 0.0
    retry_delay: float = 0.0

    def __post_init__(self) -> None:
        self.pre = self.pre or self.pre_execute
        self.post = self.post or self.post_execute
        if self.timeout_seconds is None:
            self.timeout_seconds = self.timeout
        if self.retry_delay_seconds == 0.0:
            self.retry_delay_seconds = self.retry_delay


class ToolPipeline:
    """既可独立执行注册表，也可作为 ToolRegistry 的底层流水线。"""

    BLOCKED = object()

    def __init__(
        self,
        registry: Any = None,
        middlewares: Optional[Iterable[ToolMiddleware | Handler]] = None,
        *,
        timeout: Optional[float] = None,
        retries: int = 0,
        retry_delay: float = 0.0,
    ):
        self.registry = registry
        self.middlewares: List[ToolMiddleware] = []
        self.metrics: Dict[str, int] = {}
        self.default_timeout = timeout
        self.default_retries = retries
        self.default_retry_delay = retry_delay
        for item in middlewares or []:
            self.register(item)

    def register(self, middleware: ToolMiddleware | Handler) -> None:
        for existing in self.middlewares:
            if existing is middleware:
                return
            # 多个未指定名称的中间件都使用默认名，保持原有顺序组合能力。
            if isinstance(middleware, ToolMiddleware) and middleware.name != "middleware" and existing.name == middleware.name:
                raise ValueError(f"Middleware already registered: {middleware.name}")
        self.middlewares.append(middleware if isinstance(middleware, ToolMiddleware) else ToolMiddleware(pre=middleware))

    def clear(self) -> None:
        """清空中间件和执行指标，供插件刷新使用。"""
        self.middlewares.clear()
        self.metrics.clear()

    async def execute(self, tool_or_name: Any, arguments: Optional[Dict[str, Any]] = None, handler: Optional[Handler] = None) -> Any:
        arguments = dict(arguments or {})
        registry_name: Optional[str] = None
        if isinstance(tool_or_name, str) and self.registry is not None:
            # 双向绑定时从注册表入口做权限检查；注册表回调本方法时传入的是
            # Tool 对象，因此不会递归，也不会重复执行中间件。
            if getattr(self.registry, "pipeline", None) is self:
                return await self.registry.execute(tool_or_name, arguments)
            tool = self.registry.get(tool_or_name)
            if tool is None:
                from .tools.base import ToolResult
                return ToolResult(ok=False, error=f"Unknown tool: {tool_or_name}")
            registry_name = tool_or_name
            handler = None
        else:
            tool = tool_or_name
            if handler is None:
                handler = tool.execute
        context = ToolContext(tool=tool, arguments=arguments)
        context.metadata.update(context.request_context)
        context.metadata["context"] = context.request_context
        for middleware in self.middlewares:
            if middleware.pre is None:
                continue
            decision = await _maybe_await(_call_handler(middleware.pre, context))
            if isinstance(decision, MiddlewareDecision):
                if decision.arguments is not None:
                    context.arguments = dict(decision.arguments)
                if decision.blocked:
                    from .tools.base import ToolResult
                    return decision.result or ToolResult(ok=False, error=decision.reason)
            elif isinstance(decision, ToolContext):
                context = decision
            elif isinstance(decision, dict):
                if "arguments" in decision:
                    context.arguments = dict(decision["arguments"])
                else:
                    context.arguments.update(decision)
            elif decision is False:
                from .tools.base import ToolResult
                return ToolResult(ok=False, error=f"blocked by {middleware.name}")
            if context.blocked:
                from .tools.base import ToolResult
                return ToolResult(ok=False, error=context.block_reason or f"blocked by {middleware.name}")

        async def base_invoke() -> Any:
            if registry_name is not None and self.registry is not None:
                return await self.registry.execute(registry_name, context.arguments)
            return await _maybe_await(_call_handler(handler, context.arguments))

        # execute 中间件形成洋葱式调用链，保证 before 在工具执行前发生，
        # next_call 返回的结果再经过 after 阶段返回给下一个中间件。
        invoke_chain = base_invoke
        for middleware in reversed(self.middlewares):
            if middleware.execute is None:
                continue
            next_call = invoke_chain

            async def wrapped(
                current: ToolMiddleware = middleware,
                downstream: Handler = next_call,
            ) -> Any:
                return await _maybe_await(
                    current.execute(context, downstream)
                )

            invoke_chain = wrapped

        async def invoke_with_retry() -> Any:
            retries = max([self.default_retries, *[item.retries for item in self.middlewares]])
            retry_delay = max(
                [
                    self.default_retry_delay,
                    *[item.retry_delay_seconds for item in self.middlewares],
                ]
            )
            for attempt in range(retries + 1):
                try:
                    if self.default_timeout is not None:
                        outcome = await asyncio.wait_for(
                            invoke_chain(), self.default_timeout
                        )
                    else:
                        timeouts = [
                            item.timeout_seconds
                            for item in self.middlewares
                            if item.timeout_seconds is not None
                        ]
                        if timeouts:
                            outcome = await asyncio.wait_for(
                                invoke_chain(), min(timeouts)
                            )
                        else:
                            outcome = await invoke_chain()
                    # Tool.execute 会把业务异常转换成 ToolResult(ok=False)。
                    # 失败结果同样需要触发 Pipeline 的重试策略，避免只有
                    # 超时这类未被 Tool 捕获的异常才会重试。
                    failed_result = getattr(outcome, "ok", True) is False
                    if not failed_result or attempt >= retries:
                        return outcome
                except Exception as exc:
                    if attempt >= retries:
                        raise exc
                if retry_delay > 0:
                    await asyncio.sleep(retry_delay)
        try:
            result = await invoke_with_retry()
        except Exception as exc:
            from .tools.base import ToolResult
            self.metrics["failed"] = self.metrics.get("failed", 0) + 1
            return ToolResult(ok=False, error=f"{type(exc).__name__}: {exc}")
        for middleware in self.middlewares:
            if middleware.post is not None:
                value = await _maybe_await(_call_handler(middleware.post, context, result))
                if value is not None:
                    result = value
        if context.append_context:
            from .tools.base import ToolResult
            if not isinstance(result, ToolResult):
                result = ToolResult(ok=True, value=result)
            result.append_context.extend(context.append_context)
        self.metrics["executed"] = self.metrics.get("executed", 0) + 1
        return result


@dataclass
class Plugin:
    name: str
    prompt_sections: List[PromptSection] = field(default_factory=list)
    middlewares: List[ToolMiddleware] = field(default_factory=list)
    hooks: Dict[str, List[Handler]] = field(default_factory=dict)
    mcp_servers: List[Any] = field(default_factory=list)
    skill_directories: List[str] = field(default_factory=list)
    long_task_observers: List[Handler] = field(default_factory=list)
    enabled: bool = True
    # 新增字段放在原有字段之后，保证旧代码按位置构造 Plugin 时仍兼容。
    # 插件可以直接提供已经适配好的 Tool；工厂会把它们装入统一 Registry。
    tools: List[Any] = field(default_factory=list)

    @property
    def prompt(self) -> List[PromptSection]:
        """返回 Prompt 扩展别名，便于插件作者使用统一字段名。"""
        return self.prompt_sections

    @property
    def middleware(self) -> List[ToolMiddleware]:
        """返回 Middleware 扩展别名。"""
        return self.middlewares

    @property
    def mcp(self) -> List[Any]:
        """返回 MCP 扩展别名。"""
        return self.mcp_servers

    @property
    def skills(self) -> List[Any]:
        """返回 Skill 扩展别名。"""
        return self.skill_directories


_Targets = tuple[PromptComposer, ToolPipeline, HookManager]


class PluginRegistry:
    """支持声明式和对象式插件注册。"""

    def __init__(self, *, isolate: bool = False) -> None:
        self._plugins: Dict[str, Plugin] = {}
        # import_module 可能反复返回同一 PLUGIN。宿主装配时复制插件外壳，
        # 使 enable_only 只改变本实例的 enabled，保留工具和回调的对象身份。
        self._isolate = isolate
        self._sources: Dict[str, Plugin] = {}
        # 同一个注册表可以装配多个运行时。只记录每次实际添加的对象，
        # 以便卸载、失败回滚和刷新时都保留宿主预先注册的扩展。
        self._installed: Dict[_Targets, Dict[str, Plugin]] = {}

    def register(self, plugin: Any, **kwargs: Any) -> None:
        if isinstance(plugin, str):
            plugin = Plugin(
                name=plugin,
                tools=list(kwargs.pop("tools", [])),
                long_task_observers=list(kwargs.pop("long_task_observers", [])),
                prompt_sections=list(kwargs.pop("prompt", kwargs.pop("prompt_sections", []))),
                middlewares=list(kwargs.pop("middleware", kwargs.pop("middlewares", []))),
                hooks=dict(kwargs.pop("hooks", {})),
                mcp_servers=list(kwargs.pop("mcp", kwargs.pop("mcp_servers", []))),
                skill_directories=list(kwargs.pop("skills", kwargs.pop("skill_directories", []))),
                enabled=bool(kwargs.pop("enabled", True)),
            )
        if not isinstance(plugin, Plugin):
            raise TypeError("plugin 必须是 Plugin 或插件名称")
        if self._plugins.get(plugin.name) is plugin or self._sources.get(plugin.name) is plugin:
            return
        if plugin.name in self._plugins:
            raise ValueError(f"Plugin already registered: {plugin.name}")
        if self._isolate:
            self._sources[plugin.name] = plugin
            plugin = copy(plugin)
        self._plugins[plugin.name] = plugin

    def enable(self, name: str) -> None:
        plugin = self._plugins[name]
        plugin.enabled = True
        for targets in self._installed:
            self._attach(plugin, targets)

    def disable(self, name: str) -> None:
        self._plugins[name].enabled = False
        for targets in self._installed:
            self._detach(name, targets)

    def uninstall(self, name: str) -> Optional[Plugin]:
        """卸载插件的运行时扩展并删除登记。重复卸载无副作用。"""
        for targets in self._installed:
            self._detach(name, targets)
        self._sources.pop(name, None)
        return self._plugins.pop(name, None)

    unregister = uninstall

    def enable_only(self, names: Iterable[str]) -> None:
        """切换集合时先卸载旧扩展，避免新旧插件同名工具发生短暂冲突。"""
        selected = {str(name) for name in names}
        for name in self._plugins:
            if name not in selected:
                self.disable(name)
        for name in self._plugins:
            if name in selected:
                self.enable(name)

    def get(self, name: str) -> Optional[Plugin]:
        return self._plugins.get(name)

    def names(self) -> List[str]:
        """返回所有已注册插件名称，包含当前被禁用的插件。"""
        return list(self._plugins)

    def list(self) -> List[Plugin]:
        return [item for item in self._plugins.values() if item.enabled]

    def _attach(self, plugin: Plugin, targets: _Targets) -> None:
        prompt, pipeline, hooks = targets
        installed = self._installed[targets]
        if plugin.name in installed:
            return
        owned = installed[plugin.name] = Plugin(plugin.name)
        try:
            for section in plugin.prompt_sections:
                if prompt._sections.get(section.name) is not section:
                    prompt.register(section)
                    owned.prompt_sections.append(section)
            for item in plugin.middlewares:
                if not any(existing is item for existing in pipeline.middlewares):
                    pipeline.register(item)
                    owned.middlewares.append(pipeline.middlewares[-1])
            for event, handlers in plugin.hooks.items():
                for handler in handlers if isinstance(handlers, (list, tuple)) else [handlers]:
                    if not any(existing is handler for existing in hooks.handlers(event)):
                        hooks.on(event, handler)
                        owned.hooks.setdefault(event, []).append(handler)

            # 工厂先收集扩展再创建 ToolRegistry。此时先记下归属，由工厂注册；
            # 已有注册表的独立流水线则在此直接装入，卸载时均核对对象身份。
            registry = pipeline.registry
            for tool in plugin.tools:
                if registry is not None:
                    if registry.get(tool.name) is tool:
                        continue
                    registry.register(tool)
                owned.tools.append(tool)
            for observer in plugin.long_task_observers:
                if registry is not None:
                    if observer in registry._post_call_observers:
                        continue
                    registry.add_post_call_observer(observer)
                owned.long_task_observers.append(observer)
        except Exception:
            self._detach(plugin.name, targets)
            raise

    def _detach(self, name: str, targets: _Targets) -> None:
        owned = self._installed[targets].pop(name, None)
        if owned is None:
            return
        prompt, pipeline, hooks = targets
        for section in owned.prompt_sections:
            if prompt._sections.get(section.name) is section:
                prompt.unregister(section.name)
        pipeline.middlewares[:] = [
            item for item in pipeline.middlewares
            if not any(item is added for added in owned.middlewares)
        ]
        for event, handlers in owned.hooks.items():
            for handler in handlers:
                hooks.off(event, handler)
        if pipeline.registry is not None:
            for tool in owned.tools:
                if pipeline.registry.get(tool.name) is tool:
                    pipeline.registry.unregister(tool.name)
            for observer in owned.long_task_observers:
                pipeline.registry.remove_post_call_observer(observer)

    def install(self, *, prompt: PromptComposer, middleware: ToolPipeline, hooks: HookManager) -> Dict[str, List[Any]]:
        targets = (prompt, middleware, hooks)
        installed = self._installed.setdefault(targets, {})
        previous = set(installed)
        try:
            for plugin in self.list():
                self._attach(plugin, targets)
        except Exception:
            for name in set(installed) - previous:
                self._detach(name, targets)
            raise
        return self.extensions()

    configure = install

    def extensions(self) -> Dict[str, List[Any]]:
        result = {"mcp": [], "skills": []}
        for plugin in self.list():
            result["mcp"].extend(plugin.mcp_servers)
            result["skills"].extend(plugin.skill_directories)
            if plugin.tools:
                result.setdefault("tools", []).extend(plugin.tools)
            if plugin.long_task_observers:
                result.setdefault("long_task_observers", []).extend(
                    plugin.long_task_observers
                )
        return result

    def reset_installation(
        self,
        *,
        prompt: PromptComposer,
        middleware: ToolPipeline,
        hooks: HookManager,
    ) -> Dict[str, List[Any]]:
        """仅重装指定目标上的插件，保留宿主配置、监听器及中间件指标。"""
        targets = (prompt, middleware, hooks)
        for name in list(self._installed.get(targets, {})):
            self._detach(name, targets)
        return self.install(prompt=prompt, middleware=middleware, hooks=hooks)

    def snapshot(self) -> List[Dict[str, Any]]:
        """返回插件目录快照，避免把可执行对象暴露给 API。"""
        return [
            {
                "name": plugin.name,
                "enabled": plugin.enabled,
                "prompt_count": len(plugin.prompt_sections),
                "middleware_count": len(plugin.middlewares),
                "hook_events": sorted(plugin.hooks),
                "mcp_count": len(plugin.mcp_servers),
                "skill_count": len(plugin.skill_directories),
                "tool_count": len(plugin.tools),
            }
            for plugin in self._plugins.values()
        ]
