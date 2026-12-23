"""工具抽象、工具注册表和统一执行入口。

初学者可以先记住本模块的三层关系：

``ToolResult``
    工具执行后的统一结果。成功和失败都用数据表示。

``Tool``
    一个“可执行函数 + 给模型看的名称/描述/参数 Schema”。

``ToolRegistry``
    一组按名称管理的 Tool，负责暴露 Schema、查找工具、执行工具，
    并连接权限审批和长任务观察器。

Python、REST、MCP 和 Skill 工具虽然来源不同，最后都会适配成 ``Tool``，
所以 Agent 核心不需要分别处理它们。
"""

import json
import logging
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Set

from pydantic import ValidationError

from ..harness import HookManager, ToolPipeline
from ..long_tasks.payload import public_payload
from ..permissions import ApprovalManager, PermissionMode
from ..request_context import _tool_grants, current_event_emitter, current_request_context

logger = logging.getLogger(__name__)


@dataclass
class ToolResult:
    """统一的工具执行结果，失败也作为数据返回，而不是向上抛出异常。"""

    # ``@dataclass`` 会根据这些字段自动生成 __init__ 等样板方法。
    # 因此 ToolResult(ok=True, value=123) 就能直接创建对象，不必手写构造函数。
    ok: bool
    value: Any = None
    error: Optional[str] = None
    append_context: List[str] = field(default_factory=list)

    def to_json(self) -> str:
        # ``json.dumps`` 把 Python 字典转换为 JSON 字符串。
        # ensure_ascii=False 能保留中文，而 default=str 处理不能直接 JSON
        # 序列化的对象，避免日志或工具消息再次报错。
        payload = {
            "ok": self.ok,
            "value": public_payload(self.value),
            "error": public_payload(self.error),
        }
        # 只有中间件显式追加的内容才随工具消息进入模型，保留原始 value 给观察器。
        if self.append_context:
            payload["append_context"] = self.append_context
        return json.dumps(
            payload,
            ensure_ascii=False,
            default=str,
        )


class Tool:
    """Agent 可执行的一个动作。

    ``handler`` 统一接收参数字典。Python、REST 和 MCP 工具都先适配成这个形式，
    因此 AgentEngine 无需知道具体工具来源。
    """

    def __init__(
        self,
        name: str,
        description: str,
        parameters: Dict[str, Any],
        handler: Callable[[Dict[str, Any]], Awaitable[Any]],
        *,
        # 这里的 ``*`` 表示 keywords 和 always_expose 必须用名称传入，
        # 例如 Tool(..., keywords=["天气"])，不能依赖位置顺序。
        keywords: Optional[Iterable[str]] = None,
        always_expose: bool = False,
        server_name: Optional[str] = None,
        connection_registration: Optional[Dict[str, Any]] = None,
        lazy_loaded: bool = False,
    ):
        self.name = name
        self.description = description
        self.parameters = parameters
        self.handler = handler
        # ``Iterable`` 表示只要对象可以被 for 遍历即可，例如 list、tuple 或生成器。
        # 转成 list 后，Tool 内部可以重复使用这些关键词。
        self.keywords = list(keywords or [])
        self.always_expose = always_expose
        self.skill_name: Optional[str] = None
        # MCP 工具来源 server 名称与 Agent 侧连接注册信息。
        # 连接注册信息只保存在进程内，用于捕获 connCtx；绝不来自工具返回体。
        self.server_name = server_name
        # 延迟 MCP 工具在被 load_tools 实际加载前不会出现在工具 Schema 中。
        self.lazy_loaded = bool(lazy_loaded)
        # 仅由本地 MCP Provider 为真实 loader 绑定，按公开名保存它亲自适配的对象。
        # 普通工具即使名字、server_name 和返回 JSON 完全相同，也不具备授权能力。
        self._lazy_catalog: Optional[Dict[str, Tool]] = None
        self.connection_registration = (
            dict(connection_registration)
            if isinstance(connection_registration, dict)
            else None
        )

    def openai_definition(self) -> Dict[str, Any]:
        """生成 OpenAI tool calling 协议需要的函数定义。"""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": deepcopy(self.parameters),
            },
        }

    async def execute(self, arguments: Dict[str, Any]) -> ToolResult:
        """调用工具并把异常转换成 ToolResult。

        将失败结果返回模型后，模型可以换参数重试，也可以向用户解释失败原因。
        """
        # ``try/except`` 把可能失败的代码包起来。
        # 工具失败会变成 ToolResult，而不是让整个 Agent 进程崩溃。
        try:
            value = await self.handler(arguments)
            return ToolResult(ok=True, value=value)
        except (TypeError, ValueError, ValidationError) as exc:
            logger.warning(
                "tool_validation_failed name=%s error_type=%s",
                self.name,
                type(exc).__name__,
            )
            return ToolResult(ok=False, error=str(exc))
        except Exception as exc:
            logger.exception(
                "tool_execution_failed name=%s error_type=%s",
                self.name,
                type(exc).__name__,
            )
            return ToolResult(ok=False, error=f"{type(exc).__name__}: {exc}")


class ToolRegistry:
    """按名称保存和查找工具。"""

    def __init__(
        self,
        tools: Optional[Iterable[Tool]] = None,
        *,
        pipeline: Optional[ToolPipeline] = None,
        hooks: Optional[HookManager] = None,
        permission_manager: Optional[ApprovalManager] = None,
    ):
        self._tools: Dict[str, Tool] = {}
        # Harness 扩展是可选依赖；未注入时使用原有直接执行路径。
        self.pipeline = pipeline
        if pipeline is not None and pipeline.registry is None:
            pipeline.registry = self
        self.hooks = hooks
        self.permission_manager = permission_manager
        # 工具执行成功后的观察者。长任务观察者在这里把带声明的结果改写为
        # 调度摘要，避免把原始凭据/长轮询信息交还给 LLM。
        self._post_call_observers: List[
            Callable[[Tool, Dict[str, Any], ToolResult], Any]
        ] = []
        # ``tools or []`` 让 None 表示“没有初始工具”。
        # 这里的 for 循环会依次调用 register，统一执行重复名称检查。
        for item in tools or []:
            self.register(item)

    def register(self, item: Tool) -> None:
        # 禁止静默覆盖同名工具，否则模型看到的 Schema 可能和实际执行函数不一致。
        if self._tools.get(item.name) is item:
            return
        if item.name in self._tools:
            raise ValueError(f"Tool already registered: {item.name}")
        self._tools[item.name] = item
        logger.debug("tool_registered name=%s", item.name)

    def unregister(self, name: str) -> Optional[Tool]:
        """移除工具并返回原对象，供运行时刷新或插件卸载使用。"""
        return self._tools.pop(name, None)

    def replace(self, item: Tool) -> Optional[Tool]:
        """原子替换同名工具，并返回被替换的旧对象。"""
        previous = self._tools.get(item.name)
        self._tools[item.name] = item
        logger.debug("tool_replaced name=%s", item.name)
        return previous

    def snapshot(self) -> List[Dict[str, Any]]:
        """返回不包含处理函数的工具目录快照。"""
        return [
            {
                "name": item.name,
                "description": item.description,
                "parameters": deepcopy(item.parameters),
                "server_name": getattr(item, "server_name", None),
                "skill_name": getattr(item, "skill_name", None),
                "lazy_loaded": bool(getattr(item, "lazy_loaded", False)),
            }
            for item in self._tools.values()
        ]

    def _is_exposed(self, item: Tool, allowed_names: Optional[Set[str]]) -> bool:
        """目录缓存不是授权；动态工具必须同时满足白名单和请求内的对象身份校验。"""
        if allowed_names is not None and item.name not in allowed_names:
            return False
        grants = _tool_grants()
        return not getattr(item, "lazy_loaded", False) or (grants is not None and (self, item) in grants)

    def loaded_names(self) -> Set[str]:
        """仅返回当前图经真实 loader 安装、且尚未被卸载或替换的工具名。"""
        return {
            tool.name for registry, tool in _tool_grants() or ()
            if registry is self and self.get(tool.name) is tool
        }

    def definitions(
        self, allowed_names: Optional[Set[str]] = None
    ) -> List[Dict[str, Any]]:
        """只返回当前请求允许暴露给模型的工具 Schema。"""
        # None 表示不附加名称限制，延迟工具仍需本次请求已加载。
        return [
            item.openai_definition()
            for item in self._tools.values()
            if self._is_exposed(item, allowed_names)
        ]

    def list(self) -> List[Tool]:
        return list(self._tools.values())

    def get(self, name: str) -> Optional[Tool]:
        return self._tools.get(name)

    def add_post_call_observer(
        self, observer: Callable[[Tool, Dict[str, Any], ToolResult], Any]
    ) -> None:
        if observer not in self._post_call_observers:
            self._post_call_observers.append(observer)

    def remove_post_call_observer(self, observer: Callable[..., Any]) -> None:
        """卸载插件时只移除其自身的观察器，保留宿主的长任务观察器。"""
        self._post_call_observers = [item for item in self._post_call_observers if item is not observer]

    def set_post_call_observers(
        self, observers: Iterable[Callable[[Tool, Dict[str, Any], ToolResult], Any]]
    ) -> None:
        self._post_call_observers = list(observers)

    def clear_post_call_observers(self) -> None:
        self._post_call_observers.clear()

    def set_permission_manager(self, manager: Optional[ApprovalManager]) -> None:
        """绑定宿主的审批协调器，不改变工具注册和动态授权逻辑。"""

        self.permission_manager = manager

    async def execute(
        self,
        name: str,
        arguments: Dict[str, Any],
        allowed_names: Optional[Set[str]] = None,
        call_id: str = "",
    ) -> ToolResult:
        """根据模型给出的工具名执行对应工具。"""
        item = self._tools.get(name)
        if (item is not None and not self._is_exposed(item, allowed_names)) or (
            item is None and allowed_names is not None and name not in allowed_names
        ):
            logger.warning("tool_not_exposed name=%s", name)
            return ToolResult(
                ok=False,
                error=f"Tool is not exposed for the current request: {name}",
            )
        if item is None:
            logger.warning("unknown_tool_requested name=%s", name)
            return ToolResult(ok=False, error=f"Unknown tool: {name}")
        payload = {
            "tool": item,
            "name": name,
            "arguments": dict(arguments),
            "context": current_request_context(),
        }
        if self.hooks is not None:
            payload = await self.hooks.waterfall("tools/pre-execute", payload)
            if isinstance(payload, dict):
                arguments = dict(payload.get("arguments", arguments))

        manager = self.permission_manager
        raw_permission_mode = current_request_context().get(
            "permission_mode",
            PermissionMode.FULL_ACCESS.value,
        )
        permission_mode = (
            raw_permission_mode.value
            if isinstance(raw_permission_mode, PermissionMode)
            else str(raw_permission_mode)
        )
        if manager is not None and permission_mode == PermissionMode.ASK_FOR_APPROVAL.value:
            approved, status, approval_id = await manager.request(
                session_id=str(current_request_context().get("session_id") or ""),
                tool_name=name,
                arguments=arguments,
                call_id=call_id,
                emitter=current_event_emitter(),
            )
            if not approved:
                reason = {
                    "rejected": "Tool execution rejected by user",
                    "expired": "Tool approval expired",
                    "cancelled": "Tool approval cancelled",
                    "unavailable": "Tool approval is unavailable for this request",
                }.get(status, "Tool execution requires user approval")
                return ToolResult(
                    ok=False,
                    error=f"{reason} (approval_id={approval_id})",
                )

        # 只在真实 handler 返回时记录候选，不能从中间件短路结果、post Hook
        # 或模型提供的 Schema 推导权限。整个调用最终成功后才提交这笔授权。
        loaded: List[Tool] = []

        async def invoke(actual: Dict[str, Any]) -> ToolResult:
            nonlocal arguments
            arguments = actual
            loaded.clear()
            outcome = await item.execute(actual)
            if outcome.ok and getattr(item, "_lazy_catalog", None) is not None:
                for schema in outcome.value["tools"]:
                    tool = item._lazy_catalog[schema["function"]["name"]]
                    if self.get(tool.name) is tool:
                        loaded.append(tool)
            return outcome

        if self.pipeline is None:
            result = await invoke(arguments)
        else:
            piped = await self.pipeline.execute(item, arguments, invoke)
            if piped is ToolPipeline.BLOCKED:
                result = ToolResult(
                    ok=False,
                    error="Tool execution blocked by middleware",
                )
            elif isinstance(piped, ToolResult):
                result = piped
            else:
                result = ToolResult(ok=True, value=piped)
        if self.hooks is not None:
            post_payload = await self.hooks.waterfall(
                "tools/post-execute",
                {"tool": item, "name": name, "arguments": arguments, "result": result,
                 "context": current_request_context()},
            )
            if isinstance(post_payload, dict) and isinstance(
                post_payload.get("result"), ToolResult
            ):
                result = post_payload["result"]
        for observer in list(self._post_call_observers):
            try:
                observed = observer(item, arguments, result)
                if hasattr(observed, "__await__"):
                    observed = await observed
                if isinstance(observed, ToolResult):
                    result = observed
            except Exception as exc:  # observer 失败不能影响工具主流程
                logger.warning(
                    "tool_post_call_observer_failed name=%s error_type=%s",
                    name,
                    type(exc).__name__,
                )
        grants = _tool_grants()
        if result.ok and grants is not None and self.get(name) is item:
            grants.update((self, tool) for tool in loaded)
        return result
