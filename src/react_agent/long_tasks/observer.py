"""在工具调用结束后识别长任务，登记成功后才改写模型可见结果。

纳管依据是协议字段而非工具名。监听地址、凭据和代理身份只取自宿主注册，
会话只取自当前请求作用域；外部返回的同名字段都无权覆盖它们。
"""
from __future__ import annotations

import logging
from typing import Any

from . import nominator
from .context import current_task_context
from .payload import public_payload
from .task_rules import contract_hash
from .tools_base import ToolResultProtocol

logger = logging.getLogger(__name__)


def _public_fixability(fixability: Any) -> dict[str, Any]:
    if not isinstance(fixability, dict):
        return {}
    return {
        "score": fixability.get("score"),
        "threshold": fixability.get("threshold"),
        "decision": fixability.get("decision"),
        "decisionLabel": fixability.get("decisionLabel"),
        "semanticVeto": fixability.get("semanticVeto", False),
        "isolatableSemantics": fixability.get("isolatableSemantics", False),
        "minimumSources": fixability.get("minimumSources"),
    }


def build_task_summary(task: dict[str, Any]) -> dict[str, Any]:
    """按白名单生成调度摘要，不复制监听参数、连接上下文或工具原始输出。"""
    fixability = _public_fixability(task.get("fixability"))
    terminal = task.get("terminal") if isinstance(task.get("terminal"), dict) else {}
    task_id = (
        task.get("taskId")
        or task.get("taskKey")
        or task.get("handle")
        or task.get("id")
        or ""
    )
    return {
        "status": "SCHEDULED",
        "longTask": True,
        "taskId": task_id,
        "taskKey": task.get("taskKey") or "",
        "handle": task.get("handle") or "",
        "family": task.get("family") or "",
        "watchTool": task.get("watchTool") or task.get("monitorTool") or "",
        "monitorTool": task.get("watchTool") or task.get("monitorTool") or "",
        "stream": False,
        "fixability": fixability,
        "terminalStates": task.get("terminalStates")
        or sorted(
            {
                *(terminal.get("success") or []),
                *(terminal.get("failure") or []),
                *(terminal.get("canceled") or []),
            }
        ),
        "wakeup": {
            "mode": "scheduler",
            "wakeupKey": task.get("wakeupKey"),
            "terminalDelivery": "host-session-wakeup",
        },
        "message": (
            "长任务已交由确定性调度器持续监听，请勿自行轮询或阻塞等待；"
            "任务到达终态后系统会通过唤醒消息把结果送回当前会话。"
        ),
    }


def _apply_wakeup_defaults(
    task: dict[str, Any],
    wakeup_config: Any,
) -> None:
    """仅补充合同未声明的唤醒策略；任何变更都要同步更新合同摘要。"""
    if wakeup_config is None:
        return
    contract = task.get("contract")
    if not isinstance(contract, dict):
        return
    policy = contract.get("policy")
    if not isinstance(policy, dict):
        return
    schema = policy.get("schema") if isinstance(policy.get("schema"), dict) else {}

    changed = False
    if "wakeup_first_delay_seconds" not in schema:
        value = getattr(wakeup_config, "first_delay_seconds", None)
        if value is not None:
            policy["wakeup_first_delay_seconds"] = float(value)
            changed = True
    if "max_retries" not in schema:
        value = getattr(wakeup_config, "max_retries", None)
        if value is not None:
            policy["max_retries"] = int(value)
            changed = True
    if "ack_timeout_seconds" not in schema:
        value = getattr(wakeup_config, "ack_timeout_seconds", None)
        if value is not None:
            policy["ack_timeout_seconds"] = float(value)
            changed = True
    if changed:
        contract["contractHash"] = contract_hash(contract)


class LongTaskToolObserver:
    """工具注册表的调用后观察器，按可固化性决定全剥离、部分剥离或原样返回。"""

    def __init__(
        self,
        manager: Any,
        *,
        fixability_threshold: float = nominator.DEFAULT_FIXABILITY_THRESHOLD,
        conn_ctx_ttl_seconds: float | None = None,
        wakeup_config: Any = None,
        semantic_veto: bool = False,
        isolatable_semantics: bool = False,
    ) -> None:
        self.manager = manager
        self.fixability_threshold = float(fixability_threshold)
        self.conn_ctx_ttl_seconds = conn_ctx_ttl_seconds
        self.wakeup_config = wakeup_config
        self.semantic_veto = bool(semantic_veto)
        self.isolatable_semantics = bool(isolatable_semantics)

    async def __call__(
        self,
        tool: Any,
        arguments: dict[str, Any],
        result: ToolResultProtocol,
    ) -> ToolResultProtocol:
        """统一走提名器，不能以缺少新版声明为由跳过旧版任务。

        ``ok`` 只表示宿主 handler 调用成功；MCP 的 isError/is_error 要由
        提名器在解包后检查。解析或登记失败时不能伪造已调度的成功摘要。
        """
        if not getattr(result, "ok", False):
            return result
        value = getattr(result, "value", None)

        registration = getattr(tool, "connection_registration", None)
        registration = dict(registration) if isinstance(registration, dict) else {}
        semantic_veto = bool(
            registration.get("semantic_veto", self.semantic_veto)
        )
        isolatable = bool(
            registration.get("isolatable_semantics", self.isolatable_semantics)
        )
        ttl = registration.get("conn_ctx_ttl_seconds")
        if ttl is None:
            ttl = self.conn_ctx_ttl_seconds

        try:
            task = nominator.parse_async_task_submission(
                value,
                submit_tool=getattr(tool, "name", ""),
                submit_args=arguments,
                # 自动观察面向所有工具，比显式解析更严格，不能仅凭业务
                # requestId 和工具目录里的 watchTool 就启动后台调用。
                strict_legacy=True,
                conn_ctx=registration or None,
                on_behalf_of=registration.get("on_behalf_of"),
                semantic_veto=semantic_veto,
                isolatable_semantics=isolatable,
                fixability_threshold=self.fixability_threshold,
                conn_ctx_ttl_seconds=ttl,
            )
        except Exception as exc:
            logger.warning(
                "long_task_nomination_failed tool=%s error_type=%s",
                getattr(tool, "name", ""),
                type(exc).__name__,
            )
            return result

        if not isinstance(task, dict):
            return result

        fixability = task.get("fixability") if isinstance(task.get("fixability"), dict) else {}
        decision = str(fixability.get("decision") or "none").lower()
        if decision == "none":
            # 语义否决或评分过低，既不登记也不改写业务结果。
            return result

        _apply_wakeup_defaults(task, self.wakeup_config)

        context = current_task_context()
        user_id = str(context.get("user_id") or "local")
        conversation_id = str(context.get("conversation_id") or "default")
        try:
            registered = await self.manager.register(user_id, conversation_id, task)
        except Exception as exc:
            logger.warning(
                "long_task_register_failed tool=%s error_type=%s",
                getattr(tool, "name", ""),
                type(exc).__name__,
            )
            return result

        if isinstance(registered, dict):
            task = registered

        summary = build_task_summary(task)
        if decision == "full":
            new_value: Any = summary
        else:
            # 部分剥离保留业务字段，同时检查 JSON 文本块中的凭据。投影会
            # 重建容器，不会就地修改工具结果或已登记任务的原始数据。
            clean = public_payload(value)
            new_value = clean if isinstance(clean, dict) else {"result": clean}
            new_value["longTask"] = summary
            new_value["message"] = summary["message"]

        return type(result)(
            ok=result.ok,
            value=new_value,
            error=getattr(result, "error", None),
        )


__all__ = ["LongTaskToolObserver", "build_task_summary"]
