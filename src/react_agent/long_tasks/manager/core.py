"""持久化 MCP 长任务的确定性调度器。

WATCH 只用登记时捕获的 connCtx 调用工具，校验状态版本、证据和证明链后
交由仓库原子锁定终态。WAKEUP 独立领取、投递和重试；模型策略属于宿主
适配器，调度图不直接调用模型、不读取会话或连接凭据配置。

_active_keys 只防本进程重入。每次外部等待都可能跨过租约期限，故所有
轮询分支（含错误、取消和清理）都由仓库在提交时核对原领取快照。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
import time
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import uuid4

from ..graph import build_wakeup_graph, build_watch_graph
from ..mcp_client import call_mcp_tool
from ..store import AsyncTaskStore, SQLiteTaskStore
from ..task_rules import is_terminal_task, iso, number, task_deadline_passed, watch_paused
from ..wakeup import WakeupAdapter
from .delivery import DeliverySteps, TerminalTaskCallback, wakeup_due
from .dependencies import check_dependencies as validate_dependencies
from .poll import Poll
from .terminal import Terminal
from .watch import WatchSteps

logger = logging.getLogger(__package__)

DEFAULT_SCAN_INTERVAL_SECONDS = 1.0
DEFAULT_LEASE_SECONDS = 90.0
DEFAULT_CALL_TIMEOUT_SECONDS = 60.0


class AsyncMCPTaskManager:
    """由 Runtime 管理生命周期，统一调度 WATCH 和 WAKEUP。"""

    def __init__(
        self,
        store: AsyncTaskStore | None = None,
        *,
        wakeup_adapter: WakeupAdapter | None = None,
        terminal_callback: TerminalTaskCallback | None = None,
        owner: str | None = None,
        lease_seconds: float = DEFAULT_LEASE_SECONDS,
        scan_interval_seconds: float = DEFAULT_SCAN_INTERVAL_SECONDS,
        call_timeout_seconds: float = DEFAULT_CALL_TIMEOUT_SECONDS,
        mcp_call: Callable[..., Awaitable[Any]] | None = None,
        tools: dict[str, Any] | None = None,
    ) -> None:
        self.store: AsyncTaskStore = store if store is not None else SQLiteTaskStore()
        self.wakeup_adapter: WakeupAdapter | None = wakeup_adapter
        self.terminal_callback: TerminalTaskCallback | None = terminal_callback
        self._owner = owner or f"scheduler-{socket.gethostname()}-{os.getpid()}-{uuid4().hex[:8]}"
        self._lease_seconds = float(lease_seconds)
        self._scan_interval_seconds = max(0.05, float(scan_interval_seconds))
        self._call_timeout_seconds = float(call_timeout_seconds)
        self._mcp_call: Callable[..., Awaitable[Any]] = mcp_call or call_mcp_tool
        self._tools: dict[str, Any] = dict(tools or {})
        self._scheduler_task: asyncio.Task[None] | None = None
        self._child_tasks: set[asyncio.Task[Any]] = set()
        self._active_keys: set[tuple[str, str, str]] = set()
        self._running = False
        # 配置热切换和人工处置共用这个闸门。暂停只阻止新的调度领取，
        # 不修改任务状态，也不把任务误判为终态。
        self._pause_requested = False
        # 人工处置可能正在调用远端取消或补偿工具，应用配置时必须等待它结束。
        self._intervening = 0
        # 关闭后禁止被 observer 或迟到请求隐式重新启动，避免访问已关闭的 Store。
        self._closed = False

        # 图只编译一次。节点持有本实例，而非编译时的工具、仓库或回调快照。
        self._poll = Poll(self)
        self._terminal = Terminal(self, self._poll)
        self.watch = WatchSteps(self, self._poll, self._terminal)
        self.delivery = DeliverySteps(self)
        self._watch_graph = build_watch_graph(self)
        self._wakeup_graph = build_wakeup_graph(self)

    # 生命周期

    def set_tools(self, tools: dict[str, Any] | None) -> None:
        """仅为缺少 connCtx 的旧任务提供已注册工具。"""
        self._tools = dict(tools or {})

    async def register(
        self, user_id: str, conversation_id: str, task: dict[str, Any]
    ) -> dict[str, Any]:
        """在用户和会话范围内幂等登记，返回实际获得调度资格的任务。"""
        if self._closed:
            raise RuntimeError("AsyncMCPTaskManager 已关闭，不能注册新任务")
        family = str(task.get("family") or (task.get("contract") or {}).get("family") or "").strip()
        if family:
            contract = task.get("contract") if isinstance(task.get("contract"), dict) else {}
            fixability = task.get("fixability") if isinstance(task.get("fixability"), dict) else {}
            self.store.upsert_family(
                user_id,
                conversation_id,
                family,
                {
                    "submitTool": task.get("submitTool") or contract.get("submitTool"),
                    "watchTool": task.get("watchTool") or contract.get("watchTool"),
                    "specVersion": task.get("specVersion") or contract.get("specVersion"),
                    "contractHash": contract.get("contractHash"),
                    "minEvidenceSources": contract.get("minEvidenceSources"),
                    "connCtxSummary": contract.get("connCtxSummary") or {},
                    "fixability": {
                        "score": fixability.get("score"),
                        "decision": fixability.get("decision"),
                    }
                    if fixability
                    else None,
                    "lastRegisteredAt": iso(),
                },
            )
        registered = self.store.register_once(user_id, conversation_id, task)
        self.ensure_started()
        return registered

    async def restore(self) -> int:
        """恢复未完成任务；有效租约由扫描跳过，ACKED 只补完成，不再投递。"""
        if self._closed:
            raise RuntimeError("AsyncMCPTaskManager 已关闭，不能恢复任务")
        tasks = self.store.list()
        pending = [
            task
            for task in tasks
            if (
                str(task.get("kind") or "WATCH").upper() == "WAKEUP"
                and str(task.get("state") or "").upper() not in {"DONE", "FAILED"}
            )
            or (
                str(task.get("kind") or "WATCH").upper() == "WATCH"
                and not is_terminal_task(task)
                and not watch_paused(task)
            )
        ]
        if not self._pause_requested:
            self.ensure_started()
        logger.info(
            "Async task scheduler restored pending=%s total=%s owner=%s",
            len(pending),
            len(tasks),
            self._owner,
        )
        return len(pending)

    async def shutdown(self) -> None:
        """先停扫描，再等待子任务清理租约；由 Runtime 在此后关闭仓库。"""
        if self._closed:
            return
        self._running = False
        scheduler = self._scheduler_task
        self._scheduler_task = None
        if scheduler is not None:
            scheduler.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await scheduler
        children = list(self._child_tasks)
        for child in children:
            child.cancel()
        if children:
            await asyncio.gather(*children, return_exceptions=True)
        self._child_tasks.clear()
        self._active_keys.clear()
        self._closed = True

    def ensure_started(self) -> None:
        """只从登记或恢复入口幂等启动；只读查询不启动后台任务。"""
        if self._closed:
            raise RuntimeError("AsyncMCPTaskManager 已关闭，不能重新启动")
        if self._pause_requested:
            return
        if not self._running and not (self._scheduler_task and not self._scheduler_task.done()):
            self._running = True
        if self._scheduler_task is not None and not self._scheduler_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # 同步启动阶段还没有事件循环，等待 restore 或下一次登记。
            return
        self._running = True
        self._scheduler_task = loop.create_task(
            self._scheduler_loop(),
            name="async-mcp-task-scheduler",
        )

    # 管理台控制面

    def try_pause(self) -> bool:
        """尝试在没有活动子任务时暂停新的调度领取。"""
        if self._closed:
            return False
        if self._intervening > 0:
            return False
        if self._active_keys or any(not child.done() for child in self._child_tasks):
            return False
        self._pause_requested = True
        self._running = False
        return True

    def resume(self) -> None:
        """恢复调度扫描。该操作幂等，也不会凭空创建任务。"""
        if self._closed:
            raise RuntimeError("AsyncMCPTaskManager 已关闭")
        self._pause_requested = False
        self.ensure_started()

    def check_dependencies(self, old_config: Any, new_config: Any) -> None:
        """检查未终态任务是否仍能安全使用候选配置。

        模型提示词等纯编排配置可以热切换。MCP 路由、凭据、插件集合和
        长任务存储会影响已经固化的任务，无法证明兼容时保守拒绝。
        """
        validate_dependencies(self, old_config, new_config)

    def admin_tasks(self) -> list[dict[str, Any]]:
        """返回管理台专用的脱敏任务投影，不暴露 WAKEUP 原始记录。"""
        from ..intervention import project_task

        result: list[dict[str, Any]] = []
        for task in self.store.list():
            if not isinstance(task, dict):
                continue
            projected = project_task(task, self)
            if projected:
                result.append(projected)
        return result

    async def intervene(self, task_id: str, body: dict[str, Any]) -> dict[str, Any]:
        """把人工处置委托给长任务模块，统一执行版本和授权校验。"""
        if self._closed:
            raise ValueError("长任务调度器已关闭")
        from ..intervention import intervene as execute_intervention

        return await execute_intervention(self, str(task_id), body)

    # 扫描与领取

    async def _scheduler_loop(self) -> None:
        logger.info("Async task scheduler loop started owner=%s", self._owner)
        try:
            while self._running:
                try:
                    await self.run_once(wait=False)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("Async task scheduler tick failed")
                await asyncio.sleep(self._scan_interval_seconds)
        except asyncio.CancelledError:
            raise
        finally:
            logger.info("Async task scheduler loop stopped owner=%s", self._owner)

    async def run_once(self, *, wait: bool = True, now: float | None = None) -> None:
        """扫描一次候选任务。是否能执行仍以数据库领取结果为准。"""
        # 管理台应用配置或人工处置时，调度器保持存活但不再领取新任务。
        if self._closed or self._pause_requested:
            return
        current = time.time() if now is None else float(now)
        tasks = self.store.list()
        spawned: list[asyncio.Task[Any]] = []
        for task in tasks:
            if not isinstance(task, dict):
                continue
            user_id = str(task.get("userId") or "")
            conversation_id = str(task.get("conversationId") or "")
            task_id = str(task.get("id") or "")
            if not user_id or not conversation_id or not task_id:
                continue
            key = (user_id, conversation_id, task_id)
            if key in self._active_keys:
                continue
            kind = str(task.get("kind") or "WATCH").upper()
            if kind == "WATCH":
                if not self._watch_due(task, current):
                    continue
                advance = self._advance_watch
            elif kind == "WAKEUP":
                if not wakeup_due(task, current):
                    continue
                advance = self._advance_wakeup
            else:
                continue
            self._active_keys.add(key)
            coro = self._advance_with_key(key, advance)
            child = asyncio.create_task(coro, name=f"async-task-{kind.lower()}-{task_id}")
            self._child_tasks.add(child)
            child.add_done_callback(self._child_done)
            spawned.append(child)
        if wait and spawned:
            await asyncio.gather(*spawned, return_exceptions=True)

    def _child_done(self, child: asyncio.Task[Any]) -> None:
        self._child_tasks.discard(child)
        if child.cancelled():
            return
        exc = child.exception()
        if exc is not None:
            logger.error("Async task child failed: %s", type(exc).__name__, exc_info=exc)

    def _watch_due(self, task: dict[str, Any], now: float) -> bool:
        if watch_paused(task) or is_terminal_task(task) or (
            task.get("leaseOwner") and number(task.get("leaseUntil")) > now
        ):
            return False
        next_check = task.get("nextCheckAt")
        if next_check is None:
            return True
        return number(next_check, 0.0) <= now or task_deadline_passed(task, now)

    async def _advance_with_key(
        self,
        key: tuple[str, str, str],
        advance: Callable[[str, str, str], Awaitable[None]],
    ) -> None:
        try:
            await advance(*key)
        finally:
            self._active_keys.discard(key)

    async def _advance_watch(self, user_id: str, conversation_id: str, task_id: str) -> None:
        task = self.store.claim(
            user_id,
            conversation_id,
            task_id,
            self._owner,
            self._lease_seconds,
            **({"due_only": True} if isinstance(self.store, SQLiteTaskStore) else {}),
        )
        if task is None:
            return
        task = {**task, "userId": user_id, "conversationId": conversation_id}
        try:
            initial_state: dict[str, Any] = {
                "user_id": user_id,
                "conversation_id": conversation_id,
                "task_id": task_id,
                "now": time.time(),
                "task": task,
                "done": False,
            }
            await self._watch_graph.ainvoke(initial_state)
        finally:
            self._poll.release_watch_lease(user_id, conversation_id, task)

    async def _advance_wakeup(self, user_id: str, conversation_id: str, wakeup_id: str) -> None:
        initial_state: dict[str, Any] = {
            "user_id": user_id,
            "conversation_id": conversation_id,
            "wakeup_id": wakeup_id,
            "now": time.time(),
            "done": False,
        }
        await self._wakeup_graph.ainvoke(initial_state)

    # 保留直接调用的投递入口；图本身绑定 DeliverySteps，不经这些兼容方法。
    async def _wakeup_deliver(self, state: dict[str, Any]) -> dict[str, Any]:
        return await self.delivery._wakeup_deliver(state)

    async def _wakeup_complete(self, state: dict[str, Any]) -> dict[str, Any]:
        return await self.delivery._wakeup_complete(state)

    async def _wakeup_fail(self, state: dict[str, Any]) -> dict[str, Any]:
        return await self.delivery._wakeup_fail(state)

    # 查询与取消

    def list_tasks(
        self,
        *,
        user_id: str | None = None,
        conversation_id: str | None = None,
        kind: str | None = None,
    ) -> list[dict[str, Any]]:
        """按给定范围列出任务，仅读取仓库快照。"""
        tasks = self.store.list(user_id=user_id)
        result: list[dict[str, Any]] = []
        kind_filter = str(kind or "").strip().upper() or None
        for task in tasks:
            if not isinstance(task, dict):
                continue
            if conversation_id is not None and str(task.get("conversationId") or "") != str(
                conversation_id
            ):
                continue
            if kind_filter is not None and str(task.get("kind") or "WATCH").upper() != kind_filter:
                continue
            result.append(task)
        return result

    def get_task(
        self,
        task_id: str,
        *,
        user_id: str | None = None,
        conversation_id: str | None = None,
    ) -> dict[str, Any] | None:
        """仅在两个筛选条件都未传入时允许全库按 ID 查询。"""
        if user_id is not None and conversation_id is not None:
            return self.store.get(str(user_id), str(conversation_id), str(task_id))
        getter = getattr(self.store, "get_any", None)
        if user_id is None and conversation_id is None and callable(getter):
            return getter(str(task_id))
        for task in self.store.list(user_id=user_id):
            if str(task.get("id") or "") != str(task_id):
                continue
            if conversation_id is not None and str(task.get("conversationId") or "") != str(
                conversation_id
            ):
                continue
            return task
        return None

    async def cancel_task(
        self,
        task_id: str,
        *,
        user_id: str | None = None,
        conversation_id: str | None = None,
        reason: str = "cancelled by user",
    ) -> dict[str, Any] | None:
        """尽力调用取消工具；仅终态事务实际成功时报告取消成功。"""
        task = self.get_task(task_id, user_id=user_id, conversation_id=conversation_id)
        if not isinstance(task, dict):
            return None
        uid = str(task.get("userId") or user_id or "")
        cid = str(task.get("conversationId") or conversation_id or "")
        if not uid or not cid:
            return None
        if task.get("kind", "WATCH") != "WATCH" or is_terminal_task(task):
            return {"cancelled": False, "reason": "already_terminal", "task": task}
        if (
            task.get("leaseOwner")
            and task["leaseOwner"] != self._owner
            and number(task.get("leaseUntil")) > time.time()
        ):
            return {"cancelled": False, "reason": "lease_conflict", "task": task}

        contract = task.get("contract") if isinstance(task.get("contract"), dict) else {}
        cancel_tool = str(contract.get("cancelTool") or task.get("cancelTool") or "").strip()
        cancel_result: Any = None
        cancel_error: dict[str, Any] | None = None
        if cancel_tool:
            cancel_args: dict[str, Any] = {}
            handle = str(task.get("handle") or contract.get("handle") or "").strip()
            task_key = str(task.get("taskKey") or contract.get("taskKey") or "").strip()
            if handle:
                cancel_args["handle"] = handle
            elif task_key:
                cancel_args["task_key"] = task_key
                cancel_args["taskId"] = task_key
            cancel_args.setdefault("reason", reason)
            conn_ctx = task.get("connCtx")
            try:
                cancel_result = await self._mcp_call(
                    cancel_tool,
                    cancel_args,
                    conn_ctx=conn_ctx if isinstance(conn_ctx, dict) and conn_ctx else None,
                    timeout_seconds=self._call_timeout_seconds,
                    fallback_tools=None if isinstance(conn_ctx, dict) and conn_ctx else self._tools,
                )
            except Exception as exc:
                cancel_error = {
                    "type": type(exc).__name__,
                    "message": "cancel tool call failed",
                }
                logger.warning(
                    "Cancel tool call failed task_id=%s error=%s",
                    task_id,
                    type(exc).__name__,
                )

        now = time.time()
        evidence: dict[str, Any] = {
            "state_field": "CANCELED",
            "state_version": task.get("stateVersion"),
            "result_summary": reason,
            "business_completion": "canceled",
            "state_event_id": f"cancel:{task_id}",
            "handle": task.get("handle"),
        }
        if cancel_result is not None:
            evidence["cancel_result"] = cancel_result
        if cancel_error is not None:
            evidence["cancel_error"] = cancel_error
        evidence = {key: value for key, value in evidence.items() if value not in (None, "")}
        result = {
            "status": "CANCELED",
            "message": reason,
            "cancelResult": cancel_result,
        }
        outcome = await self._finalize_with_internal_evidence(
            uid,
            cid,
            task,
            terminal_state="CANCELED",
            evidence=evidence,
            result=result,
            now=now,
            cancel_requested=True,
        )
        updated = self.store.get(uid, cid, str(task.get("id") or task_id))
        if not outcome or not outcome.get("locked"):
            reason = (
                "already_terminal"
                if updated and is_terminal_task(updated)
                else ((outcome or {}).get("reason") or "lease_conflict")
            )
            return {"cancelled": False, "reason": reason, "task": updated}
        return {"cancelled": True, "task": updated}

    async def _finalize_with_internal_evidence(
        self,
        user_id: str,
        conversation_id: str,
        task: dict[str, Any],
        *,
        terminal_state: str,
        evidence: dict[str, Any],
        result: Any,
        now: float,
        cancel_requested: bool = False,
    ) -> dict[str, Any] | None:
        """普通取消和人工处置共用内部证明与条件锁定。"""
        return await self._terminal.finalize_with_internal_evidence(
            user_id,
            conversation_id,
            task,
            terminal_state=terminal_state,
            evidence=evidence,
            result=result,
            now=now,
            cancel_requested=cancel_requested,
        )
