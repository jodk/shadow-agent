"""聊天请求的应用层编排。

这个模块承接 API 路由与 Agent 之间的用例逻辑。它负责保证同一会话的
轮次顺序、构造本轮上下文、选择能力、绑定 RuntimeContext、保存结果和
处理审批管理器。HTTP 层只需要把产生的 AgentEvent 编码成 SSE。
"""
from __future__ import annotations

import asyncio
import logging
from contextlib import aclosing
from dataclasses import dataclass
from typing import Any, AsyncIterator, Callable, Dict, Optional, Set
from uuid import uuid4

from ..events import AgentEvent
from ..memory import SQLiteMemory
from ..model import TokenUsage
from ..permissions import ApprovalManager, PermissionMode
from ..runtime import AgentRuntime, RuntimeContext

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ChatServiceSettings:
    """记忆检索参数的稳定快照。"""

    recent_limit: int = 8
    keyword_limit: int = 5
    vector_limit: int = 5
    fused_limit: int = 8
    rrf_k: int = 60
    cross_session: bool = False


class ChatService:
    """编排一轮聊天请求，不依赖 FastAPI。"""

    def __init__(
        self,
        *,
        memory_provider: Callable[[], SQLiteMemory | None],
        runtime_provider: Callable[[], AgentRuntime | None],
        approval_manager: ApprovalManager,
        capability_router: Any = None,
        capability_router_provider: Callable[[], Any] | None = None,
        settings: ChatServiceSettings | None = None,
    ) -> None:
        self._memory_provider = memory_provider
        self.runtime_provider = runtime_provider
        self.approval_manager = approval_manager
        self._capability_router_provider = (
            capability_router_provider or (lambda: capability_router)
        )
        self.settings = settings or ChatServiceSettings()
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._session_permission_modes: dict[str, PermissionMode] = {}

    def _memory(self) -> SQLiteMemory:
        memory = self._memory_provider()
        if memory is None:
            raise RuntimeError("Memory is not ready")
        return memory

    @property
    def session_locks(self) -> dict[str, asyncio.Lock]:
        """保留给会话删除等生命周期操作使用。"""

        return self._session_locks

    def default_permission_mode(self) -> PermissionMode:
        return PermissionMode.FULL_ACCESS

    def permission_mode(self, session_id: str) -> PermissionMode:
        return self._session_permission_modes.get(
            session_id,
            self.default_permission_mode(),
        )

    def set_permission_mode(
        self,
        session_id: str,
        mode: PermissionMode,
    ) -> PermissionMode:
        self._session_permission_modes[session_id] = mode
        return mode

    async def clear_session(self, session_id: str) -> None:
        """按聊天用例的顺序释放审批、权限、消息和向量索引。"""

        lock = self._session_locks.setdefault(session_id, asyncio.Lock())
        async with lock:
            await self.approval_manager.cancel_session(session_id)
            self._session_permission_modes.pop(session_id, None)
            memory = self._memory()
            memory.delete_session(session_id)
            vector_store = memory.vector_store
            if vector_store is not None:
                try:
                    await vector_store.delete_session(session_id)
                except Exception as exc:
                    logger.error(
                        "session_vector_delete_failed type=%s",
                        type(exc).__name__,
                    )

    async def stream(
        self,
        *,
        session_id: str,
        message: str,
        permission_mode: PermissionMode | None = None,
        checkpoint_thread_id: str | None = None,
        checkpoint_resume: bool = False,
    ) -> AsyncIterator[AgentEvent]:
        """产生一轮聊天事件。

        当前用户消息只在此处追加一次，并在送入模型前强制放到上下文末尾。
        这样检索结果不能覆盖本轮输入，也不会把上一轮答案当作当前答案。
        """

        if permission_mode is not None:
            self.set_permission_mode(session_id, permission_mode)
        lock = self._session_locks.setdefault(session_id, asyncio.Lock())
        async with lock:
            async for event in self._stream_locked(
                session_id=session_id,
                message=message,
                checkpoint_thread_id=checkpoint_thread_id,
                checkpoint_resume=checkpoint_resume,
            ):
                yield event

    async def _stream_locked(
        self,
        *,
        session_id: str,
        message: str,
        checkpoint_thread_id: str | None = None,
        checkpoint_resume: bool = False,
    ) -> AsyncIterator[AgentEvent]:
        memory = self._memory()
        if not checkpoint_resume:
            memory.append_message(
                session_id,
                {"role": "user", "content": message},
            )
        checkpoint_thread_id = checkpoint_thread_id or f"agent:{uuid4().hex}"
        yield AgentEvent(
            "connected",
            {
                "session_id": session_id,
                "permission_mode": self.permission_mode(session_id).value,
                "checkpoint_thread_id": checkpoint_thread_id,
                "checkpoint_resumed": checkpoint_resume,
            },
        )

        context = await memory.build_context(
            session_id,
            current_message=message,
            recent_limit=self.settings.recent_limit,
            keyword_limit=self.settings.keyword_limit,
            vector_limit=self.settings.vector_limit,
            fused_limit=self.settings.fused_limit,
            rrf_k=self.settings.rrf_k,
            cross_session=self.settings.cross_session,
        )
        current_message = {"role": "user", "content": message}
        context = [item for item in context if item != current_message]
        context.append(current_message)
        logger.info(
            "chat_context_built session_id=%s context_message_count=%d",
            session_id,
            len(context),
        )

        selection = None
        # 已装配能力路由时，路由结果是本轮工具暴露范围的唯一来源。
        # 没有能力路由器的嵌入式最小运行时保留 None 语义，由宿主自行暴露工具。
        allowed_tools: Optional[Set[str]] = None
        capability_router = self._capability_router_provider()
        if capability_router is not None:
            try:
                selection = await capability_router.route(message)
                allowed_tools = set(selection.tool_names)
                yield AgentEvent(
                    "capability_route",
                    {
                        "skill_names": selection.skill_names,
                        "tool_count": len(selection.tool_names),
                        "skill_tokens": selection.skill_tokens,
                        "tool_tokens": selection.tool_tokens,
                    },
                )
            except Exception as exc:
                logger.error(
                    "capability_route_failed type=%s",
                    type(exc).__name__,
                )
                allowed_tools = {
                    item.name
                    for item in capability_router.registry.list()
                    if item.always_expose
                    or item.name in capability_router.config.always_tools
                }
                yield AgentEvent(
                    "capability_route",
                    {
                        "skill_names": [],
                        "tool_count": len(allowed_tools),
                        "skill_tokens": 0,
                        "tool_tokens": 0,
                        "degraded": True,
                    },
                )

        current = RuntimeContext(
            request_id=uuid4().hex,
            session_id=session_id,
            conversation_id=session_id,
            selected_skills=list(selection.skill_names) if selection else [],
            exposed_tools=sorted(allowed_tools or ()),
            permission_mode=self.permission_mode(session_id).value,
            metadata={
                "checkpoint_thread_id": checkpoint_thread_id,
                "checkpoint_resume": checkpoint_resume,
            },
        )
        runtime = self.runtime_provider()
        if runtime is None:
            raise RuntimeError("Agent runtime is not ready")

        final_content = ""
        run_usage = TokenUsage()
        try:
            events = runtime.stream(
                context,
                context=current,
                additional_instructions=(
                    selection.skill_instructions if selection else ""
                ),
                allowed_tool_names=allowed_tools,
            )
            async with aclosing(events):
                async for event in events:
                    if event.type == "assistant_completed":
                        final_content = event.data["content"]
                        run_usage = TokenUsage(
                            **event.data.get("usage", {})
                        )
                    yield event
        except Exception as exc:
            logger.error("chat_failed type=%s", type(exc).__name__)
            yield AgentEvent(
                "error",
                {"message": "聊天处理失败，请查看服务端日志"},
            )
            return

        if final_content:
            memory.append_message(
                session_id,
                {"role": "assistant", "content": final_content},
            )
            session_usage = memory.add_usage(session_id, run_usage)
            logger.info(
                "chat_completed session_id=%s answer_length=%d "
                "prompt_tokens=%d completion_tokens=%d total_tokens=%d "
                "session_total_tokens=%d",
                session_id,
                len(final_content),
                run_usage.prompt_tokens,
                run_usage.completion_tokens,
                run_usage.total_tokens,
                session_usage.total_tokens,
            )
            yield AgentEvent(
                "done",
                {
                    "content": final_content,
                    "usage": run_usage.as_dict(),
                    "session_usage": session_usage.as_dict(),
                },
            )
