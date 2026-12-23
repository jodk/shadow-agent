"""FastAPI 服务：管理 Runtime 生命周期，转发流事件与只读诊断。"""
from __future__ import annotations

import json
import logging
import os
from contextlib import aclosing, asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Dict, Optional

from fastapi import FastAPI, HTTPException, Response
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.routing import APIRoute
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.types import Receive, Scope, Send

from .admin.models import AdminError
from .admin.routes import admin_response, register_admin_routes
from .admin.service import RuntimeSlot
from .chat import ChatService, ChatServiceSettings
from .long_tasks.payload import public_payload
from .long_tasks.state_equiv import normalize_state
from .permissions import ApprovalManager, PermissionMode
from .runtime import AgentRuntime


STATIC_DIR = Path(__file__).with_name("static")
logger = logging.getLogger(__name__)


class _RuntimeRoute(APIRoute):
    """覆盖完整 ASGI 响应，不能在仅返回 StreamingResponse 时就释放闸门。"""

    async def handle(self, scope: Scope, receive: Receive, send: Send) -> None:
        slot = scope["app"].state.runtime_slot
        try:
            with slot.request():
                await super().handle(scope, receive, send)
        except AdminError as error:
            await admin_response({}, error)(scope, receive, send)


class _ChatStream(StreamingResponse):
    """断流时也在原任务中关闭生成器，确保上下文及 Runtime 活跃计数及时复位。"""

    async def stream_response(self, send: Send) -> None:
        async with aclosing(self.body_iterator):
            await super().stream_response(send)


class ChatRequest(BaseModel):
    """POST /api/chat/stream 的请求体。"""

    # Pydantic Field 会增加运行时校验；min_length=1 表示不能是空字符串。
    session_id: str = Field(min_length=1)
    message: str = Field(min_length=1)
    permission_mode: Optional[PermissionMode] = None
    checkpoint_thread_id: Optional[str] = Field(default=None, min_length=1)
    checkpoint_resume: bool = False


class PermissionSettingsRequest(BaseModel):
    permission_mode: PermissionMode


class ApprovalDecisionRequest(BaseModel):
    session_id: str = Field(min_length=1)


def _public_chat_data(data: Dict[str, Any]) -> Dict[str, Any]:
    """仅隔离聊天原文；附带的任务结果、证据等仍按 MCP 规则递归脱敏。"""
    # 文本片段可能恰好是一段完整 JSON。不能解码后再拼回，否则空白、转义、
    # 甚至用户讨论的字段都会改变。工具消息的 content 不走这个例外。
    metadata = data.copy()
    text = {
        key: metadata.pop(key)
        for key in ("content", "delta")
        if isinstance(metadata.get(key), str)
    }
    return {**public_payload(metadata), **text}


def format_sse_event(event_type: str, data: Dict[str, Any]) -> str:
    """把一个 Agent 事件编码为标准 Server-Sent Events 帧。

    SSE 使用空行分隔事件；事件名称放在 ``event:``，JSON 数据放在 ``data:``。
    """
    # SSE 的 data 行必须是字符串，所以先把 Python 字典序列化成 JSON。
    if event_type in {"assistant_delta", "assistant_completed", "done"}:
        safe_data = _public_chat_data(data)
    else:
        safe_data = public_payload(data)
    payload = json.dumps(safe_data, ensure_ascii=False)
    return f"event: {event_type}\ndata: {payload}\n\n"


def create_app(
    runtime: Optional[AgentRuntime] = None,
    config_path: Path | None = None,
) -> FastAPI:
    """创建 FastAPI 应用，所有聊天执行都通过 AgentRuntime。"""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        """启动生产 Runtime，注入 Runtime 的所有权由调用方负责。"""
        if runtime is not None:
            runtime.set_permission_manager(app.state.approval_manager)
            try:
                yield
            finally:
                await app.state.approval_manager.close()
            return

        try:
            await slot.start()
            slot.current.set_permission_manager(app.state.approval_manager)
            logger.info("application_started tool_count=%d mcp_provider_count=%d long_tasks_enabled=%s",
                        len(app.state.runtime.registry.list_tools()), len(app.state.mcp_providers),
                        app.state.task_manager is not None)
            yield
        finally:
            await app.state.approval_manager.close()
            await slot.close()
            logger.info("application_stopped")

    # FastAPI 实例负责注册路由、管理请求和执行 lifespan。
    app = FastAPI(title="Learning ReAct Agent", lifespan=lifespan)
    path = Path(config_path or os.getenv("AGENT_CONFIG") or "config.yaml").absolute()
    slot = app.state.runtime_slot = RuntimeSlot(path, app.state)
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    app.state.runtime = runtime
    app.state.memory = runtime.memory if runtime is not None else None
    app.state.memory_recent_limit = 8
    app.state.memory_keyword_limit = 5
    app.state.memory_vector_limit = 5
    app.state.memory_fused_limit = 8
    app.state.memory_rrf_k = 60
    app.state.memory_cross_session = False
    if runtime is not None:
        app_config = runtime.config.agent
        app.state.memory_recent_limit = app_config.recent_messages
        app.state.memory_keyword_limit = app_config.keyword_memory_limit
        app.state.memory_vector_limit = app_config.vector_memory_limit
        app.state.memory_fused_limit = app_config.fused_memory_limit
        app.state.memory_rrf_k = app_config.rrf_k
        app.state.memory_cross_session = app_config.cross_session_memory
        app.state.mcp_providers = runtime.built.providers
        app.state.capability_router = runtime.built.capability_router
        app.state.task_store = runtime.built.task_store
        app.state.task_manager = runtime.built.task_manager
        app.state.wakeup_adapter = runtime.built.wakeup_adapter
    else:
        app.state.mcp_providers = []
        app.state.capability_router = None
        app.state.task_store = None
        app.state.task_manager = None
        app.state.wakeup_adapter = None
    app.state.approval_manager = ApprovalManager()
    if runtime is not None:
        runtime.set_permission_manager(app.state.approval_manager)
    app.state.chat_service = ChatService(
        memory_provider=lambda: app.state.memory,
        runtime_provider=lambda: app.state.runtime,
        approval_manager=app.state.approval_manager,
        capability_router_provider=lambda: app.state.capability_router,
        settings=ChatServiceSettings(
            recent_limit=app.state.memory_recent_limit,
            keyword_limit=app.state.memory_keyword_limit,
            vector_limit=app.state.memory_vector_limit,
            fused_limit=app.state.memory_fused_limit,
            rrf_k=app.state.memory_rrf_k,
            cross_session=app.state.memory_cross_session,
        ),
    )

    register_admin_routes(app, static_dir=STATIC_DIR)
    app.router.route_class = _RuntimeRoute

    @app.get("/health")
    async def health() -> dict[str, Any]:
        """只读探针：不装配、不恢复、不拉取工具，也不暴露配置和能力正文。"""
        runtime = app.state.runtime
        if runtime is None:
            raise HTTPException(status_code=503, detail="Runtime not ready")
        # 显式允许的字段才可对外，避免后续内部诊断字段意外进入匿名探针。
        info = runtime.health()
        return {key: info[key] for key in (
            "name", "fingerprint", "started", "stopped", "revision", "memory",
            "long_tasks", "providers", "tools",
        ) if key in info}

    # @app.get 是路由装饰器：把函数注册成 GET / 的处理函数。
    @app.get("/")
    async def home() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/api/tools")
    async def list_tools() -> list[dict[str, Any]]:
        """给前端或开发者查看当前可用工具，不包含工具处理函数本身。"""
        logger.debug("tools_list_requested")
        runtime = app.state.runtime
        if runtime is None:
            raise HTTPException(status_code=503, detail="Runtime not ready")
        # 列表推导式把内部 Tool 对象转换成前端可序列化的普通字典。
        return public_payload([
            {
                "name": item.name,
                "description": item.description,
                "parameters": item.parameters,
            }
            for item in runtime.registry.list_tools()
        ])

    @app.get("/api/sessions")
    async def list_sessions() -> list[dict[str, Any]]:
        """返回左侧会话列表。"""
        logger.debug("sessions_list_requested")
        return app.state.memory.list_sessions()

    @app.get("/api/sessions/{session_id}")
    async def get_session(session_id: str) -> dict[str, Any]:
        logger.debug("session_requested session_id=%s", session_id)
        return {
            "messages": [
                _public_chat_data(message)
                if message.get("role") in {"user", "assistant"}
                else public_payload(message)
                for message in app.state.memory.get_messages(session_id)
            ],
            "usage": app.state.memory.get_usage(session_id).as_dict(),
        }

    @app.get("/api/sessions/{session_id}/permissions")
    async def get_permissions(session_id: str) -> dict[str, str]:
        service = app.state.chat_service
        return {
            "permission_mode": service.permission_mode(session_id).value,
            "default": service.default_permission_mode().value,
        }

    @app.put("/api/sessions/{session_id}/permissions")
    async def set_permissions(
        session_id: str,
        request: PermissionSettingsRequest,
    ) -> dict[str, str]:
        service = app.state.chat_service
        service.set_permission_mode(session_id, request.permission_mode)
        return {
            "permission_mode": request.permission_mode.value,
            "default": service.default_permission_mode().value,
        }

    @app.get("/api/sessions/{session_id}/usage")
    async def get_session_usage(session_id: str) -> dict[str, Any]:
        """单独查询会话累计 token，便于前端或其他客户端刷新统计。"""
        logger.debug("session_usage_requested session_id=%s", session_id)
        return app.state.memory.get_usage(session_id).as_dict()

    # ------------------------------------------------------------------
    # MCP 异步长任务查询 / 取消 / 终态结果
    # ------------------------------------------------------------------

    @app.get("/api/tasks")
    async def list_tasks(
        user_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
        kind: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        manager = getattr(app.state, "task_manager", None)
        if manager is None:
            return []
        tasks = manager.list_tasks(
            user_id=user_id,
            conversation_id=conversation_id,
            kind=kind,
        )
        return public_payload(tasks)

    @app.get("/api/tasks/{task_id}")
    async def get_task(
        task_id: str,
        user_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
    ) -> dict[str, Any]:
        manager = getattr(app.state, "task_manager", None)
        if manager is None:
            raise HTTPException(status_code=503, detail="Long tasks are disabled")
        task = manager.get_task(
            task_id,
            user_id=user_id,
            conversation_id=conversation_id,
        )
        if task is None:
            raise HTTPException(status_code=404, detail="Task not found")
        return public_payload(task)

    @app.post("/api/tasks/{task_id}/cancel")
    async def cancel_task(
        task_id: str,
        user_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
        reason: str = "cancelled by user",
    ) -> dict[str, Any]:
        manager = getattr(app.state, "task_manager", None)
        if manager is None:
            raise HTTPException(status_code=503, detail="Long tasks are disabled")
        result = await manager.cancel_task(
            task_id,
            user_id=user_id,
            conversation_id=conversation_id,
            reason=reason,
        )
        if result is None:
            raise HTTPException(status_code=404, detail="Task not found")
        return public_payload(result)

    @app.post("/api/chat/approvals/{approval_id}/approve")
    async def approve_tool_call(
        approval_id: str,
        request: ApprovalDecisionRequest,
    ) -> dict[str, Any]:
        try:
            return await app.state.approval_manager.decide(
                approval_id,
                session_id=request.session_id,
                approved=True,
            )
        except KeyError:
            raise HTTPException(status_code=404, detail="Approval not found") from None
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=f"Approval is already {exc}") from None

    @app.post("/api/chat/approvals/{approval_id}/reject")
    async def reject_tool_call(
        approval_id: str,
        request: ApprovalDecisionRequest,
    ) -> dict[str, Any]:
        try:
            return await app.state.approval_manager.decide(
                approval_id,
                session_id=request.session_id,
                approved=False,
            )
        except KeyError:
            raise HTTPException(status_code=404, detail="Approval not found") from None
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=f"Approval is already {exc}") from None

    @app.get("/api/tasks/{task_id}/result")
    async def get_task_result(
        task_id: str,
        user_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
    ) -> Any:
        # 详情与结果共用一次只读查询和脱敏，避免 evidence / proofChain 绕过过滤。
        task = await get_task(task_id, user_id, conversation_id)
        normalized = normalize_state(task.get("terminalState") or task.get("state"))
        terminal = bool(
            task.get("terminalLockedAt")
            or task.get("terminalState")
            or normalized["terminal"]
        )
        if not terminal:
            return Response(
                status_code=409,
                media_type="application/json",
                content=json.dumps(
                    {
                        "taskId": task_id,
                        "status": normalized["state"],
                        "terminal": False,
                    },
                    ensure_ascii=False,
                ),
            )
        return {
            "taskId": task_id,
            "status": task.get("terminalState") or normalized["state"],
            "terminalState": task.get("terminalState") or normalized["state"],
            "terminal": True,
            "stateVersion": task.get("stateVersion"),
            "result": task.get("lastResult"),
            "evidence": task.get("evidence"),
            "proofChain": task.get("proofChain"),
            "wakeupKey": task.get("wakeupKey"),
            "wakeupTaskId": task.get("wakeupTaskId"),
            "wakeupState": task.get("wakeupState"),
        }

    @app.delete("/api/sessions/{session_id}", status_code=204)
    async def clear_session(session_id: str) -> Response:
        await app.state.chat_service.clear_session(session_id)
        logger.info("session_deleted session_id=%s", session_id)
        return Response(status_code=204)

    @app.post("/api/chat/stream")
    async def chat(request: ChatRequest) -> StreamingResponse:
        logger.info(
            "chat_started session_id=%s message_length=%d",
            request.session_id,
            len(request.message),
        )
        service = app.state.chat_service

        async def generate() -> AsyncIterator[str]:
            """把聊天用例事件编码为标准 SSE。"""
            async for event in service.stream(
                session_id=request.session_id,
                message=request.message,
                permission_mode=request.permission_mode,
                checkpoint_thread_id=request.checkpoint_thread_id,
                checkpoint_resume=request.checkpoint_resume,
            ):
                # 每个事件都显式声明所属会话。浏览器可能在会话切换或
                # 中止请求后仍收到代理缓存中的旧事件，客户端需要据此丢弃
                # 不属于当前请求的事件。
                event_data = dict(event.data or {})
                event_data["session_id"] = request.session_id
                yield format_sse_event(event.type, event_data)

        # 禁用缓存和常见反向代理缓冲，避免代理攒齐完整回答后才交给浏览器。
        return _ChatStream(
            generate(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    return app
