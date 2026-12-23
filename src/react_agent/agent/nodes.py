"""LangGraph 节点实现。

每个节点都是一个 Async 函数（或可调用对象），接收 ``AgentState`` 和
LangGraph 传入的 ``config``，只返回自己修改过的状态字段。

节点职责表
==========

=============  ============================================================
节点            职责
=============  ============================================================
prepare        组装 system 提示词、工具 Schema，并初始化运行状态
call_model     调用一次模型，转发流式文本，保存 assistant 消息和 usage
execute_tools  顺序执行模型请求的工具调用，并把 tool 结果写回对话
complete       发射最终回答事件，标记运行完成
limit_reached  达到 max_steps 上限时发射错误事件
=============  ============================================================

边界说明
========

本模块只依赖：

- ``ChatModel`` 抽象接口（通过 ``ModelInvoker``）；
- ``ToolRegistry`` 抽象接口；
- 事件发射协议（通过 ``streaming.emit_event``）；
- ``AgentState`` 数据契约。

节点不导入 ``api``、``memory``、``capabilities`` 或 ``long_tasks``。
长任务纳管通过 ``ToolRegistry`` 的 post-call observer 机制完成，Agent 核心
不需要知道它的存在。
"""

import json
import logging
import time
from copy import deepcopy
from typing import Any, Dict, List, Optional, Set

from langchain_core.runnables import RunnableConfig

from ..model import ChatModel, ToolCall
from ..harness import HookManager, PromptComposer
from ..tools import ToolRegistry
from ..request_context import current_request_context
from .model_invoker import ModelInvoker
from .state import (
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_RUNNING,
    AgentState,
    add_usage,
    empty_usage,
)
from .streaming import emit_event


logger = logging.getLogger(__name__)


class AgentNodes:
    """封装 ReAct 流程的全部节点逻辑。

    依赖通过构造函数注入而不是在模块顶层导入具体实现：
    传入什么模型、什么工具注册表，Agent 就使用什么。
    """

    def __init__(
        self,
        model: ChatModel,
        tools: ToolRegistry,
        *,
        prompt_composer: Optional[PromptComposer] = None,
        hooks: Optional[HookManager] = None,
    ):
        self.model = model
        self.tools = tools
        self.prompt_composer = prompt_composer or PromptComposer()
        self.hooks = hooks or HookManager()
        # 适配模型流式/非流式差异，节点内部只需调用 invoke()。
        self._model_invoker = ModelInvoker(model)

    async def prepare(
        self,
        state: AgentState,
        config: RunnableConfig,
    ) -> Dict[str, Any]:
        """准备节点：把本轮输入转换成模型可直接使用的上下文。

        主要工作：

        1. 如果能力路由提供了 ``additional_instructions``，追加到 system 提示词；
        2. 把 system 消息放到历史消息最前面，形成 ``conversation``；
        3. 根据 ``allowed_tool_names`` 生成本轮暴露给模型的 tools Schema；
        4. 初始化 step、usage 和状态字段。

        该节点不发射外部事件，只写日志；它把“输入整理”与“模型调用”分开，
        使模型节点更专注，也让测试可以单独验证提示词和工具过滤逻辑。
        """

        base_prompt = state.get("system_prompt") or "You are a helpful assistant."
        additional_instructions = (
            state.get("additional_instructions") or ""
        ).strip()

        messages = deepcopy(state.get("messages") or [])

        # state 中的 allowed_tool_names 是可序列化的 list；ToolRegistry 的
        # definitions()/execute() 接口使用 set 做 O(1) 判断，因此这里按需转换。
        allowed_list = state.get("allowed_tool_names")
        allowed_names: Optional[Set[str]] = (
            set(allowed_list) if allowed_list is not None else None
        )
        tool_definitions = self.tools.definitions(allowed_names)
        exposed = {item["function"]["name"] for item in tool_definitions}
        context = current_request_context()
        # 业务变量可直接插值，也可用 variables.xxx；保留字段由宿主提供，
        # 不允许同名业务变量伪造用户身份、工具数量或暴露范围。
        variables = {
            **(context.get("variables") or {}),
            **context,
            "context": context,
            "message_count": len(messages),
        }
        for key in ("tools", "exposed_tools", "tool_count", "has_tools"):
            variables.pop(key, None)
        system_prompt = await self.prompt_composer.acompose(
            base_prompt,
            additional_instructions=additional_instructions,
            exposed_tool_names=[
                item["function"]["name"] for item in tool_definitions
            ],
            variables=variables,
        )
        prepared = await self.hooks.waterfall(
            "agent/pre-step",
            {
                "context": current_request_context(),
                "system_prompt": system_prompt,
                "messages": messages,
                "tool_definitions": tool_definitions,
            },
        )
        if isinstance(prepared, dict):
            system_prompt = str(prepared.get("system_prompt", system_prompt))
            messages = list(prepared.get("messages", messages))
            # 瀑布可以清空或收窄 Schema，但不能超出路由允许的工具集合。
            tool_definitions = [
                item for item in prepared.get("tool_definitions", tool_definitions)
                if item["function"]["name"] in exposed
            ]
        # 新列表：不修改调用方传入的 messages，也不与其他并发请求共享列表。
        conversation: List[Dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            *messages,
        ]

        logger.info(
            "agent_run_started message_count=%d tool_count=%d max_steps=%d",
            len(messages),
            len(tool_definitions),
            int(state.get("max_steps", 0)),
        )

        return {
            "conversation": conversation,
            "tool_definitions": tool_definitions,
            "step": 0,
            "usage": state.get("usage") or empty_usage(),
            "pending_tool_calls": [],
            "last_assistant_content": "",
            "final_answer": "",
            "status": STATUS_RUNNING,
            "error": "",
            "plan": [],
            "plan_index": 0,
            "plan_results": [],
            "planning_phase": "",
        }

    async def plan(
        self,
        state: AgentState,
        config: RunnableConfig,
    ) -> Dict[str, Any]:
        """规划节点：先把用户目标拆成有限、可执行的步骤。

        规划调用不暴露业务工具，避免模型在“写计划”阶段提前产生副作用。
        计划解析采用 JSON 优先、纯文本行回退，兼容能力不同的 OpenAI 兼容
        模型；解析失败时退化为一个“直接完成用户请求”的步骤，而不是让整轮
        对话因为格式不稳定而失败。
        """

        conversation = list(state.get("conversation") or [])
        max_plan_steps = max(1, int(state.get("max_plan_steps", 6)))
        planning_prompt = (
            "请为当前用户任务制定一个简短执行计划。"
            "只返回 JSON 对象，格式为 {\"steps\":[\"步骤1\",\"步骤2\"]}；"
            f"最多 {max_plan_steps} 步。每步必须是具体动作，不要调用工具，不要解释。"
        )
        planner_messages = [
            *conversation,
            {"role": "user", "content": planning_prompt},
        ]
        emit_event(config, "model_started", {"step": 0, "phase": "planning"})

        async def forward_delta(delta: str) -> None:
            # 规划文本不是最终答复，使用独立事件，避免前端把 JSON 当成回答展示。
            emit_event(config, "plan_delta", {"content": delta})

        try:
            response = await self._model_invoker.invoke(
                planner_messages,
                [],
                on_delta=forward_delta,
            )
        except Exception as exc:
            logger.exception("agent_plan_failed")
            message = f"{type(exc).__name__}: {exc}"
            emit_event(config, "error", {"message": message})
            return {
                "status": STATUS_FAILED,
                "error": message,
                "planning_phase": "failed",
            }

        usage = self._model_invoker.response_usage(response)
        accumulated_usage = add_usage(state.get("usage"), usage)
        emit_event(config, "model_usage", {**usage.as_dict(), "step": 0, "phase": "planning"})

        plan = self._parse_plan(response.message.content, max_plan_steps)
        emit_event(
            config,
            "plan_created",
            {"steps": plan, "count": len(plan)},
        )
        return {
            "usage": accumulated_usage,
            "plan": plan,
            "plan_index": 0,
            "plan_results": [],
            "planning_phase": "executing",
            "status": STATUS_RUNNING,
            "error": "",
        }

    async def plan_step(
        self,
        state: AgentState,
        config: RunnableConfig,
    ) -> Dict[str, Any]:
        """把当前计划步骤作为执行指令加入对话，然后交给普通工具循环。"""

        plan = list(state.get("plan") or [])
        index = int(state.get("plan_index", 0))
        if not plan or index >= len(plan):
            return {"planning_phase": "synthesizing"}

        instruction = (
            f"当前计划步骤（{index + 1}/{len(plan)}）：{plan[index]}\n"
            "请完成这一步。需要可靠外部信息时调用工具；完成后用简短文本说明本步结果。"
        )
        conversation = [
            *(state.get("conversation") or []),
            {"role": "user", "content": instruction},
        ]
        emit_event(
            config,
            "plan_step_started",
            {"index": index, "step": plan[index], "total": len(plan)},
        )
        return {
            "conversation": conversation,
            "planning_phase": "executing",
            "pending_tool_calls": [],
        }

    async def next_plan_step(
        self,
        state: AgentState,
        config: RunnableConfig,
    ) -> Dict[str, Any]:
        """记录当前步骤结果并把下一步指令放入对话。"""

        plan = list(state.get("plan") or [])
        index = int(state.get("plan_index", 0))
        results = list(state.get("plan_results") or [])
        if plan and index < len(plan):
            result = state.get("last_assistant_content") or ""
            results.append({"index": index, "step": plan[index], "result": result})
            emit_event(
                config,
                "plan_step_completed",
                {"index": index, "step": plan[index], "result": result},
            )
        next_index = index + 1
        return {
            "plan_index": next_index,
            "plan_results": results,
            "last_assistant_content": "",
            "pending_tool_calls": [],
        }

    async def synthesize(
        self,
        state: AgentState,
        config: RunnableConfig,
    ) -> Dict[str, Any]:
        """汇总节点：禁用工具，让模型只根据计划结果生成用户可见答案。"""

        plan = list(state.get("plan") or [])
        index = int(state.get("plan_index", 0))
        results = list(state.get("plan_results") or [])
        if plan and index < len(plan):
            results.append(
                {
                    "index": index,
                    "step": plan[index],
                    "result": state.get("last_assistant_content") or "",
                }
            )
            emit_event(
                config,
                "plan_step_completed",
                {
                    "index": index,
                    "step": plan[index],
                    "result": state.get("last_assistant_content") or "",
                },
            )

        result_text = json.dumps(results, ensure_ascii=False)
        conversation = [
            *(state.get("conversation") or []),
            {
                "role": "user",
                "content": (
                    "所有计划步骤已经完成。请根据以下步骤结果直接回答用户，"
                    "不要再调用工具，不要提及内部计划。\n"
                    f"步骤结果：{result_text}"
                ),
            },
        ]
        return {
            "conversation": conversation,
            "tool_definitions": [],
            "allowed_tool_names": [],
            "plan_results": results,
            "planning_phase": "synthesizing",
            "pending_tool_calls": [],
            "last_assistant_content": "",
        }

    async def call_model(
        self,
        state: AgentState,
        config: RunnableConfig,
    ) -> Dict[str, Any]:
        """模型节点：执行一次模型调用并记录 assistant 响应。

        事件顺序（与重构前 API 契约保持一致）：

        ``model_started`` -> ``assistant_delta``* -> ``model_usage``

        如果模型调用抛出异常，本节点负责把它转换成 ``error`` 事件并标记
        ``status=failed``；条件边随后直接结束图，不再执行工具或收尾节点。
        """

        step = int(state.get("step", 0)) + 1
        conversation = list(state.get("conversation") or [])
        tool_definitions = deepcopy(state.get("tool_definitions") or [])
        exposed = {item["function"]["name"] for item in tool_definitions}

        logger.info("model_step_started step=%d", step)
        emit_event(config, "model_started", {"step": step})
        request_payload = await self.hooks.waterfall(
            "agent/request",
            {
                "step": step,
                "context": current_request_context(),
                "conversation": conversation,
                "tool_definitions": tool_definitions,
            },
        )
        if isinstance(request_payload, dict):
            conversation = list(request_payload.get("conversation", conversation))
            tool_definitions = [
                item for item in request_payload.get("tool_definitions", tool_definitions)
                if item["function"]["name"] in exposed
            ]
        # 固定本步执行白名单。即使同批首条调用成功加载了新工具，余下调用也
        # 不能抢先执行模型尚未看见的 Schema。
        allowed = [item["function"]["name"] for item in tool_definitions]

        # 流式文本增量回调：闭包捕获本轮 step，保证事件中的 step 字段准确。
        async def forward_delta(delta: str) -> None:
            emit_event(
                config,
                "assistant_delta",
                {"content": delta, "step": step},
            )
            # 与模型流同一任务逐片等待，保证顺序；取消或异常不会留下后台 Hook。
            if self.hooks.handlers("llm/stream"):
                await self.hooks.emit(
                    "llm/stream",
                    {"delta": delta, "step": step, "context": current_request_context()},
                )

        try:
            response = await self._model_invoker.invoke(
                conversation,
                tool_definitions,
                on_delta=forward_delta,
            )
        except Exception as exc:
            # 捕获模型层异常并转成事件，保证 Web 端能收到明确错误而不是断流。
            logger.exception("model_step_failed step=%d", step)
            message = f"{type(exc).__name__}: {exc}"
            emit_event(config, "error", {"message": message})
            return {
                "step": step,
                "status": STATUS_FAILED,
                "error": message,
            }

        assistant = response.message
        usage = self._model_invoker.response_usage(response)
        accumulated_usage = add_usage(state.get("usage"), usage)

        logger.info(
            "model_step_completed step=%d tool_call_count=%d "
            "prompt_tokens=%d completion_tokens=%d total_tokens=%d estimated=%s",
            step,
            len(assistant.tool_calls),
            usage.prompt_tokens,
            usage.completion_tokens,
            usage.total_tokens,
            usage.estimated,
        )
        emit_event(
            config,
            "model_usage",
            {**usage.as_dict(), "step": step},
        )

        # 把 assistant 消息写回对话历史。即使本轮只有工具调用、没有文本，
        # 也必须保存带 tool_calls 的 assistant 消息，因为后续 tool 消息需要
        # 通过 tool_call_id 与它对应。
        assistant_payload: Dict[str, Any] = {
            "role": "assistant",
            "content": assistant.content,
        }
        if assistant.tool_calls:
            assistant_payload["tool_calls"] = [
                self._serialize_tool_call_for_openai(call)
                for call in assistant.tool_calls
            ]

        # 新列表：不原地修改状态里的 conversation，保持不可变更新风格。
        next_conversation = [*conversation, assistant_payload]

        return {
            "step": step,
            "usage": accumulated_usage,
            "allowed_tool_names": allowed,
            "conversation": next_conversation,
            "pending_tool_calls": [
                self._serialize_tool_call(call) for call in assistant.tool_calls
            ],
            "last_assistant_content": assistant.content or "",
            "status": STATUS_RUNNING,
            "error": "",
        }

    async def execute_tools(
        self,
        state: AgentState,
        config: RunnableConfig,
    ) -> Dict[str, Any]:
        """工具节点：顺序执行模型请求的所有工具调用。

        为什么在同一个节点里循环执行而不是为每个工具建一个节点？

        - 一个 assistant 消息可能同时请求多个工具；
        - 当前行为要求按模型给出的顺序逐个执行并依次发射事件；
        - 工具结果需要按顺序追加到同一个 ``conversation`` 列表。

        工具自身的异常已经由 ``ToolRegistry.execute()`` 统一转换成
        ``ToolResult(ok=False, ...)``，因此本节点不需要用 try/except 包裹，
        失败结果也会作为 tool 消息返回给模型，让模型决定重试或解释。
        """

        conversation = list(state.get("conversation") or [])
        pending_calls = list(state.get("pending_tool_calls") or [])

        allowed_list = state.get("allowed_tool_names")
        allowed_names: Optional[Set[str]] = (
            set(allowed_list) if allowed_list is not None else None
        )

        for call in pending_calls:
            call_id = str(call.get("id") or "")
            name = str(call.get("name") or "")
            raw_arguments = call.get("arguments")
            arguments = (
                dict(raw_arguments) if isinstance(raw_arguments, dict) else {}
            )

            started_at = time.perf_counter()
            logger.info(
                "tool_call_started name=%s call_id=%s argument_keys=%s",
                name,
                call_id,
                sorted(arguments.keys()),
            )
            emit_event(
                config,
                "tool_started",
                {"id": call_id, "name": name, "arguments": arguments},
            )

            result = await self.tools.execute(
                name,
                arguments,
                allowed_names=allowed_names,
                call_id=call_id,
            )

            logger.info(
                "tool_call_completed name=%s call_id=%s ok=%s elapsed_ms=%.2f",
                name,
                call_id,
                result.ok,
                (time.perf_counter() - started_at) * 1000,
            )
            emit_event(
                config,
                "tool_finished",
                {
                    "id": call_id,
                    "name": name,
                    "ok": result.ok,
                    "value": result.value,
                    "error": result.error,
                },
            )

            # tool 消息通过 tool_call_id 关联到上一条 assistant 的 tool_calls。
            conversation.append(
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "name": name,
                    "content": result.to_json(),
                }
            )

        # 只追加本图已授权的工具，保留 pre-step 对既有 Schema 的修改。
        definitions = list(state.get("tool_definitions") or [])
        added = self.tools.loaded_names() - {item["function"]["name"] for item in definitions}
        if added:
            definitions.extend(self.tools.definitions(added))
        return {
            "conversation": conversation,
            "tool_definitions": definitions,
            "pending_tool_calls": [],
        }

    async def complete(
        self,
        state: AgentState,
        config: RunnableConfig,
    ) -> Dict[str, Any]:
        """收尾节点：模型已经给出最终文本回答时发射完成事件。"""

        content = state.get("last_assistant_content") or ""
        usage = dict(state.get("usage") or {})

        logger.info(
            "agent_run_completed answer_length=%d prompt_tokens=%d "
            "completion_tokens=%d total_tokens=%d estimated=%s",
            len(content),
            int(usage.get("prompt_tokens", 0)),
            int(usage.get("completion_tokens", 0)),
            int(usage.get("total_tokens", 0)),
            bool(usage.get("estimated", False)),
        )
        emit_event(
            config,
            "assistant_completed",
            {"content": content, "usage": usage},
        )
        return {
            "status": STATUS_COMPLETED,
            "final_answer": content,
        }

    async def limit_reached(
        self,
        state: AgentState,
        config: RunnableConfig,
    ) -> Dict[str, Any]:
        """上限节点：模型连续请求工具直到用完 max_steps 时结束本轮运行。"""

        max_steps = int(state.get("max_steps", 0))
        message = f"Maximum agent steps reached ({max_steps})."
        logger.error("agent_run_failed reason=max_steps max_steps=%d", max_steps)
        emit_event(config, "error", {"message": message})
        return {
            "status": STATUS_FAILED,
            "error": message,
        }

    @staticmethod
    def _serialize_tool_call(call: ToolCall) -> Dict[str, Any]:
        """把模型层 ``ToolCall`` 转成状态中的可序列化字典。"""

        return {
            "id": call.id,
            "name": call.name,
            "arguments": call.arguments,
        }

    @staticmethod
    def _serialize_tool_call_for_openai(call: ToolCall) -> Dict[str, Any]:
        """转换成 OpenAI chat 协议中 assistant.tool_calls 的格式。

        OpenAI 协议要求 ``function.arguments`` 是 JSON 字符串，而不是字典。
        """

        return {
            "id": call.id,
            "type": "function",
            "function": {
                "name": call.name,
                "arguments": json.dumps(call.arguments, ensure_ascii=False),
            },
        }

    @staticmethod
    def _parse_plan(content: Optional[str], max_plan_steps: int) -> List[str]:
        """解析规划模型输出，并清理空步骤、重复步骤和 Markdown 包裹。"""

        raw = (content or "").strip()
        candidate: Any = None
        if raw:
            try:
                candidate = json.loads(raw)
            except json.JSONDecodeError:
                # 某些模型会用 ```json ... ``` 包裹 JSON；只去掉外围代码围栏，
                # 不对步骤正文做激进清洗，避免破坏用户语言。
                if raw.startswith("```") and raw.endswith("```"):
                    stripped = raw[3:-3].strip()
                    if stripped.lower().startswith("json"):
                        stripped = stripped[4:].lstrip()
                    try:
                        candidate = json.loads(stripped)
                    except json.JSONDecodeError:
                        candidate = None

        if isinstance(candidate, dict):
            candidate = candidate.get("steps")
        if not isinstance(candidate, list):
            # JSON 失败时允许模型返回 Markdown 编号列表作为保守回退。
            candidate = [
                line.lstrip("-*0123456789.、）) ").strip()
                for line in raw.splitlines()
                if line.strip()
            ]

        steps: List[str] = []
        seen: Set[str] = set()
        for item in candidate:
            if isinstance(item, dict):
                item = item.get("step") or item.get("description") or ""
            text = str(item).strip()
            if text and text not in seen:
                steps.append(text)
                seen.add(text)
            if len(steps) >= max_plan_steps:
                break
        return steps or ["直接完成用户请求"]
