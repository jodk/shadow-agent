"""FastAPI 服务：管理 Runtime 生命周期，转发流事件与只读诊断。"""
from __future__ import annotations

import json
import logging
import os
from contextlib import aclosing, asynccontextmanager, nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, AsyncIterator, Dict, Optional
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Response
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.routing import APIRoute
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.types import Receive, Scope, Send

from .admin.models import AdminError
from .admin.routes import admin_response, register_admin_routes
from .admin.service import RuntimeSlot
from .agent import StreamingAgent
from .long_tasks.payload import public_payload
from .long_tasks.state_equiv import normalize_state
from .memory import SQLiteMemory
from .model import TokenUsage
from .runtime import RuntimeContext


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
    agent: Optional[StreamingAgent] = None,
    config_path: Path | None = None,
) -> FastAPI:
    """创建 FastAPI 应用。

    参数只依赖抽象的 ``StreamingAgent`` 协议，而不是具体的 LangGraph 实现；
    测试时可直接传入假的 Agent，真实启动时根据 config_path 构建 Agent。
    """
    def init_embedded_memory(app: FastAPI) -> None:
        """嵌入模式也支持不触发 lifespan 的 ASGI 客户端，不写项目数据目录。"""
        app.state.temp_dir = TemporaryDirectory(prefix="react-agent-")
        app.state.memory = SQLiteMemory(Path(app.state.temp_dir.name) / "memory.db")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        """仅生产模式拥有完整 Runtime；注入的 Agent 及其外部资源不由 API 关闭。"""
        if agent is not None:
            if app.state.memory is None:
                init_embedded_memory(app)
            try:
                yield
            finally:
                await app.state.memory.close()
                app.state.temp_dir.cleanup()
                app.state.memory = None
            return

        try:
            await slot.start()
            logger.info("application_started tool_count=%d mcp_provider_count=%d long_tasks_enabled=%s",
                        len(app.state.agent.tools.list()), len(app.state.mcp_providers),
                        app.state.task_manager is not None)
            yield
        finally:
            await slot.close()
            logger.info("application_stopped")

    # FastAPI 实例负责注册路由、管理请求和执行 lifespan。
    app = FastAPI(title="Learning ReAct Agent", lifespan=lifespan)
    path = Path(config_path or os.getenv("AGENT_CONFIG") or "config.yaml").absolute()
    slot = app.state.runtime_slot = RuntimeSlot(path, app.state)
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    app.state.agent = agent
    app.state.runtime = None
    app.state.memory = None
    if agent is not None:
        init_embedded_memory(app)
    app.state.memory_recent_limit = 8
    app.state.memory_keyword_limit = 5
    app.state.memory_vector_limit = 5
    app.state.memory_fused_limit = 8
    app.state.memory_rrf_k = 60
    app.state.memory_cross_session = True
    app.state.mcp_providers = []
    app.state.capability_router = None
    app.state.task_store = None
    app.state.task_manager = None
    app.state.wakeup_adapter = None

    register_admin_routes(app, static_dir=STATIC_DIR)
    app.router.route_class = _RuntimeRoute

    @app.get("/health")
    async def health() -> dict[str, Any]:
        """只读探针：不装配、不恢复、不拉取工具，也不暴露配置和能力正文。"""
        runtime = app.state.runtime
        if runtime is None:
            if agent is None:
                raise HTTPException(status_code=503, detail="Runtime not ready")
            return {"started": True, "stopped": False, "long_tasks": False, "providers": 0}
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
        # 列表推导式把内部 Tool 对象转换成前端可序列化的普通字典。
        return public_payload([
            {
                "name": item.name,
                "description": item.description,
                "parameters": item.parameters,
            }
            for item in app.state.agent.tools.list()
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
        app.state.memory.delete_session(session_id)
        if app.state.memory.vector_store is not None:
            try:
                await app.state.memory.vector_store.delete_session(session_id)
            except Exception as exc:
                logger.error("session_vector_delete_failed type=%s", type(exc).__name__)
        logger.info("session_deleted session_id=%s", session_id)
        return Response(status_code=204)

    @app.post("/api/chat/stream")
    async def chat(request: ChatRequest) -> StreamingResponse:
        logger.info(
            "chat_started session_id=%s message_length=%d",
            request.session_id,
            len(request.message),
        )
        app.state.memory.append_message(
            request.session_id,
            {"role": "user", "content": request.message},
        )

        # generate 是异步生成器；StreamingResponse 会边迭代边发送内容。
        async def generate() -> AsyncIterator[str]:
            """异步生成标准 SSE，每个事件都以空行作为边界。"""
            final_content = ""
            run_usage = TokenUsage()
            # 先立即发送一个小事件，让浏览器尽快收到响应头并确认连接已建立。
            # yield 暂停生成器，并把一帧 SSE 交给客户端。
            yield format_sse_event(
                "connected",
                {"session_id": request.session_id},
            )
            # await 等待上下文检索完成；期间事件循环可以处理其他请求。
            context = await app.state.memory.build_context(
                request.session_id,
                current_message=request.message,
                recent_limit=app.state.memory_recent_limit,
                keyword_limit=app.state.memory_keyword_limit,
                vector_limit=app.state.memory_vector_limit,
                fused_limit=app.state.memory_fused_limit,
                rrf_k=app.state.memory_rrf_k,
                cross_session=app.state.memory_cross_session,
            )
            logger.info(
                "chat_context_built session_id=%s context_message_count=%d",
                request.session_id,
                len(context),
            )
            try:
                if app.state.capability_router is None:
                    # 仅供 create_app(agent=...) 这类测试/嵌入式调用使用。
                    selection = None
                    allowed_tools = None
                else:
                    try:
                        selection = await app.state.capability_router.route(
                            request.message
                        )
                        allowed_tools = set(selection.tool_names)
                        yield format_sse_event(
                            "capability_route",
                            {
                                "skill_names": selection.skill_names,
                                "tool_count": len(selection.tool_names),
                                "skill_tokens": selection.skill_tokens,
                                "tool_tokens": selection.tool_tokens,
                            },
                        )
                    except Exception as exc:
                        # 能力检索属于优化层，不能阻断主问答。路由失败时只保留
                        # 配置的核心工具，避免把全部工具重新暴露给模型。
                        logger.error("capability_route_failed type=%s", type(exc).__name__)
                        selection = None
                        allowed_tools = set(
                            app.state.capability_router.config.always_tools
                        )
                        yield format_sse_event(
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
                    session_id=request.session_id,
                    conversation_id=request.session_id,
                    selected_skills=list(selection.skill_names) if selection else [],
                    exposed_tools=sorted(allowed_tools or ()),
                )
                runtime = app.state.runtime
                # 仅注入旧 StreamingAgent 时由 API 绑定上下文；生产路径统一交给 Runtime。
                with current.bind() if runtime is None else nullcontext():
                    events = (runtime or app.state.agent).stream(
                        context,
                        additional_instructions=selection.skill_instructions if selection else "",
                        allowed_tool_names=allowed_tools,
                        **({"context": current} if runtime is not None else {}),
                    )
                    async with aclosing(events):
                        async for event in events:
                            if event.type == "assistant_completed":
                                final_content = event.data["content"]
                                run_usage = TokenUsage(**event.data.get("usage", {}))
                            yield format_sse_event(event.type, event.data)
            except Exception as exc:
                # SDK 异常正文可能包含连接头或请求内容，日志只记录错误类型。
                logger.error("chat_failed type=%s", type(exc).__name__)
                yield format_sse_event(
                    "error",
                    {"message": "聊天处理失败，请查看服务端日志"},
                )
                return
            if final_content:
                # 完整回答落库，下一轮可以通过最近消息或检索找回。
                app.state.memory.append_message(
                    request.session_id,
                    {"role": "assistant", "content": final_content},
                )
                session_usage = app.state.memory.add_usage(
                    request.session_id, run_usage
                )
                logger.info(
                    "chat_completed session_id=%s answer_length=%d "
                    "prompt_tokens=%d completion_tokens=%d total_tokens=%d "
                    "session_total_tokens=%d",
                    request.session_id,
                    len(final_content),
                    run_usage.prompt_tokens,
                    run_usage.completion_tokens,
                    run_usage.total_tokens,
                    session_usage.total_tokens,
                )
                yield format_sse_event(
                    "done",
                    {
                        "content": final_content,
                        "usage": run_usage.as_dict(),
                        "session_usage": session_usage.as_dict(),
                    },
                )

        # 禁用缓存和常见反向代理缓冲，避免代理攒齐完整回答后才交给浏览器。
        # StreamingResponse 不会等待 generate 全部执行后才返回。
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
