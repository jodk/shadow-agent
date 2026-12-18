"""管理台页面与受保护的配置、长任务接口。"""
from __future__ import annotations

import logging
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional
from uuid import uuid4

from fastapi import APIRouter, FastAPI, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.routing import APIRoute

from ..long_tasks.payload import public_payload
from . import security
from .models import AdminError
from .skill_preview import read_preview

logger = logging.getLogger(__name__)


def admin_response(data: Any, error: AdminError | None = None) -> JSONResponse:
    """管理接口统一信封；错误正文只允许来自安全的管理异常。"""
    return JSONResponse(
        {"code": error.code if error else "OK", "message": error.message if error else "操作成功",
         "requestId": f"req_{uuid4().hex}", "data": data},
        status_code=error.status if error else 200, headers={"Cache-Control": "no-store"},
    )


async def _confirmed_body(request: Request) -> dict[str, Any]:
    """鉴权后才解析写请求，不让校验错误携带输入片段或密钥。"""
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
        raise AdminError(415, "INVALID_REQUEST", "请使用 JSON 提交")
    try:
        body = await request.json()
    except (ValueError, RecursionError):
        raise AdminError(422, "INVALID_REQUEST", "请求不是有效的 JSON") from None
    if not isinstance(body, dict) or body.get("confirm") is not True:
        raise AdminError(403, "FORBIDDEN", "请再次确认操作及风险")
    return body


class _AdminRoute(APIRoute):
    """所有管理端点在参数处理之前鉴权；PATCH 独占，其余操作持有读闸。"""

    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        handler = super().get_route_handler()

        async def protected(request: Request) -> Response:
            slot = request.app.state.runtime_slot
            try:
                security.authorize(request, slot.current.config, slot.path)
                with nullcontext() if request.method == "PATCH" else slot.request():
                    return await handler(request)
            except AdminError as error:
                return admin_response({}, error)
            except Exception as exc:
                logger.error("admin_request_failed type=%s", type(exc).__name__)
                return admin_response({}, AdminError(500, "INTERNAL_ERROR", "管理操作失败，请核对服务状态"))

        return protected


def register_admin_routes(app: FastAPI, *, static_dir: Path) -> None:
    """注册公开页面与管理接口，运行版本由同一个请求闸托管。"""
    slot = app.state.runtime_slot

    @app.get("/admin", include_in_schema=False)
    async def admin() -> FileResponse:
        """静态外壳不含配置或凭据，读取管理数据仍需逐次鉴权。"""
        return FileResponse(static_dir / "admin.html", headers={"Cache-Control": "no-store"})

    router = APIRouter(prefix="/api/admin", route_class=_AdminRoute)

    @router.get("/config")
    async def admin_config() -> JSONResponse:
        return admin_response(slot.project())

    @router.patch("/config")
    async def apply_config(request: Request) -> JSONResponse:
        return admin_response(await slot.apply(await _confirmed_body(request)))

    @router.post("/skills/preview")
    async def preview_skill(request: Request) -> JSONResponse:
        """鉴权并取得读闸后，才读取上传的文本。"""
        return admin_response(await read_preview(request))

    @router.get("/tasks")
    async def admin_tasks(
        conversationId: Optional[str] = None,
        state: Optional[str] = None,
    ) -> JSONResponse:
        manager = app.state.task_manager
        if manager is None:
            return admin_response([])
        tasks = manager.admin_tasks()
        if not isinstance(tasks, list):
            raise AdminError(500, "INTERNAL_ERROR", "任务查询返回格式无效")
        if conversationId is not None:
            tasks = [
                task for task in tasks
                if isinstance(task, dict)
                and str(task.get("conversationId") or "") == conversationId
            ]
        if state is not None:
            wanted = state.strip().upper()
            tasks = [
                task for task in tasks
                if isinstance(task, dict)
                and str(task.get("state") or "").upper() == wanted
            ]
        return admin_response(public_payload(tasks))

    @router.post("/tasks/{task_id}/intervention")
    async def intervene(task_id: str, request: Request) -> JSONResponse:
        body = await _confirmed_body(request)
        fields = {"action", "reason", "confirm", "expectedStateVersion", "userId", "conversationId"}
        if (body.keys() != fields
                or not all(isinstance(body[k], str) and body[k].strip()
                           for k in ("action", "reason", "userId", "conversationId"))
                or body["action"] not in {"resume", "ack", "cancel", "retry_wakeup", "compensate"}
                or type(body["expectedStateVersion"]) is not int):
            raise AdminError(422, "INVALID_REQUEST", "请核对任务范围、版本、操作及处理原因")
        manager = app.state.task_manager
        try:
            result = None if manager is None else await manager.intervene(task_id, body)
        except ValueError:
            raise AdminError(409, "TASK_CONFLICT", "任务状态或权限不允许此操作，请刷新任务") from None
        if result is None:
            raise AdminError(404, "NOT_FOUND", "未找到指定任务")
        return admin_response(public_payload(result))

    app.include_router(router)
