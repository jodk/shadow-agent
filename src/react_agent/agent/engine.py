"""Agent 图执行引擎：驱动编译后的 LangGraph 并输出事件流。

本模块把 LangGraph 的执行模型封装为 Runtime 使用的内部执行器：

- ``stream()``：异步生成器，实时产出 ``AgentEvent``；
- ``run()``：只返回最终文本，供不关心中间过程的调用方使用。

为什么需要“图后台任务 + 事件队列”？
====================================

LangGraph 的 ``ainvoke()`` 会等整张图执行完毕才返回，而 Web 页面需要在模型
逐字生成、工具开始执行时立即收到事件。因此这里：

1. 用 ``asyncio.create_task`` 在后台运行 ``graph.ainvoke()``；
2. 把 ``EventBridge`` 放进 LangGraph 的 ``configurable``，节点通过它实时入队；
3. 当前协程从 ``bridge.iter_events()`` 取事件并 ``yield`` 给调用方；
4. 图执行完毕（或异常）时在 ``finally`` 中关闭队列并回收后台任务。

这样既保留了原有 API 的实时流式语义，又让 LangGraph 成为真正的控制流核心。
"""

import asyncio
import logging
from typing import Any, AsyncIterator, Dict, List, Mapping, Optional, Set
from uuid import uuid4

from ..events import AgentEvent
from ..model import ChatModel
from ..request_context import current_request_context, request_scope
from ..tools import ToolRegistry
from ..harness import HookManager, PromptComposer
from .graph import build_plan_and_execute_graph, build_react_graph
from .nodes import AgentNodes
from .routing import infer_strategy
from .state import STATUS_RUNNING, AgentState, empty_usage
from .streaming import EVENT_EMITTER_CONFIG_KEY, EventBridge


logger = logging.getLogger(__name__)


class AgentEngine:
    """由 LangGraph 驱动的内部执行引擎。

    引擎只负责根据当前消息选择执行图并发出事件。生命周期、权限上下文和
    应用级能力由 AgentRuntime 管理。
    """

    def __init__(
        self,
        model: ChatModel,
        tools: Optional[ToolRegistry] = None,
        system_prompt: str = "You are a helpful assistant.",
        max_steps: int = 10,
        max_plan_steps: int = 6,
        prompt_composer: Optional[PromptComposer] = None,
        hooks: Optional[HookManager] = None,
        checkpointer: Any = None,
    ):
        if int(max_plan_steps) < 1:
            raise ValueError("max_plan_steps 必须大于等于 1")
        self.model = model
        self.tools = tools or ToolRegistry()
        self.system_prompt = system_prompt
        self.max_steps = max_steps
        self.max_plan_steps = int(max_plan_steps)

        # 节点对象持有模型和工具依赖；图对象只持有拓扑。
        self.prompt_composer = prompt_composer or PromptComposer()
        self.hooks = hooks or HookManager()
        self.checkpointer = checkpointer
        self.nodes = AgentNodes(
            model=self.model,
            tools=self.tools,
            prompt_composer=self.prompt_composer,
            hooks=self.hooks,
        )
        # 两张图在构造时编译一次。请求执行时按本轮用户意图选择图，保证
        # 同一个 Runtime 可以安全并发服务多个会话。
        self.react_graph = build_react_graph(self.nodes, checkpointer)
        self.plan_graph = build_plan_and_execute_graph(self.nodes, checkpointer)

    def _build_initial_state(
        self,
        messages: List[Dict[str, Any]],
        additional_instructions: str,
        allowed_tool_names: Optional[Set[str]],
        owner: Optional[Mapping[str, Any]] = None,
    ) -> AgentState:
        """构造一次图执行的初始状态。

        注意：

        - ``allowed_tool_names`` 是集合时排序后转成 list，保证状态可序列化且
          行为确定；空集合 ``set()`` 与 ``None`` 语义不同：前者表示不暴露任何
          工具，后者不附加名称限制，延迟工具仍需本轮加载；
        - 每次调用都创建全新的字典/列表，避免不同请求之间共享可变状态。
        """

        selected_strategy = infer_strategy(messages)
        normalized_allowed = (
            sorted(allowed_tool_names)
            if allowed_tool_names is not None
            else None
        )
        return {
            "messages": list(messages),
            "additional_instructions": additional_instructions,
            "allowed_tool_names": normalized_allowed,
            "system_prompt": self.system_prompt,
            "max_steps": self.max_steps,
            "strategy": selected_strategy,
            "max_plan_steps": self.max_plan_steps,
            "step": 0,
            "usage": empty_usage(),
            "pending_tool_calls": [],
            "last_assistant_content": "",
            "final_answer": "",
            "status": STATUS_RUNNING,
            "error": "",
            "plan": [],
            "plan_index": 0,
            "plan_results": [],
            "planning_phase": "",
            "checkpoint_user_id": str((owner or {}).get("user_id") or "local"),
            "checkpoint_session_id": str((owner or {}).get("session_id") or ""),
            "checkpoint_conversation_id": str(
                (owner or {}).get("conversation_id") or ""
            ),
        }

    async def _execute_graph(
        self,
        initial_state: AgentState,
        bridge: EventBridge,
        graph: Any,
        *,
        thread_id: Optional[str] = None,
        resume: bool = False,
        owner: Optional[Mapping[str, Any]] = None,
    ) -> None:
        """在后台任务中运行 LangGraph，并保证结束时关闭事件队列。"""

        configurable: Dict[str, Any] = {
            # 节点通过 ``streaming.get_event_emitter(config)`` 获取本桥。
            EVENT_EMITTER_CONFIG_KEY: bridge,
        }
        if thread_id:
            configurable["thread_id"] = thread_id
        config: Dict[str, Any] = {
            "configurable": configurable,
            # LangGraph 默认递归上限为 25。每一步 tool calling 会经过
            # call_model -> execute_tools 两个超级步，max_steps 较大时需要
            # 显式调高上限，否则会在正常循环中被误判为递归超限。
            "recursion_limit": max(
                25,
                self.max_steps * 2 + self.max_plan_steps * 2 + 10,
            ),
        }
        try:
            graph_input: Optional[AgentState] = initial_state
            if resume:
                snapshot = await graph.aget_state(config)
                if not snapshot.values:
                    raise ValueError("找不到可恢复的 Agent checkpoint")
                if not snapshot.next:
                    raise ValueError("Agent checkpoint 已完成，没有可续跑的节点")
                stored_owner = snapshot.values
                for key in (
                    "checkpoint_user_id",
                    "checkpoint_session_id",
                    "checkpoint_conversation_id",
                ):
                    expected = str(
                        (owner or {}).get(key.removeprefix("checkpoint_")) or ""
                    )
                    actual = str(stored_owner.get(key) or "")
                    if expected and actual and expected != actual:
                        raise PermissionError("Agent checkpoint 所属上下文不匹配")
                # 重新使用当前请求的权限白名单和身份上下文，避免旧快照
                # 越过本轮的权限控制。其它业务状态仍由 checkpoint 保留。
                await graph.aupdate_state(
                    config,
                    {
                        "allowed_tool_names": initial_state.get("allowed_tool_names"),
                        "additional_instructions": initial_state.get(
                            "additional_instructions", ""
                        ),
                        "checkpoint_user_id": initial_state.get(
                            "checkpoint_user_id", ""
                        ),
                        "checkpoint_session_id": initial_state.get(
                            "checkpoint_session_id", ""
                        ),
                        "checkpoint_conversation_id": initial_state.get(
                            "checkpoint_conversation_id", ""
                        ),
                    },
                )
                graph_input = None
            context = current_request_context()
            with request_scope(context, event_emitter=bridge):
                await graph.ainvoke(graph_input, config=config)
        finally:
            # 无论成功还是异常都关闭队列，外层 iter_events() 才能退出。
            bridge.close()

    async def stream(
        self,
        messages: List[Dict[str, Any]],
        *,
        additional_instructions: str = "",
        allowed_tool_names: Optional[Set[str]] = None,
        checkpoint_thread_id: Optional[str] = None,
        checkpoint_resume: bool = False,
        checkpoint_owner: Optional[Mapping[str, Any]] = None,
    ) -> AsyncIterator[AgentEvent]:
        """异步迭代 Agent 运行过程中的事件。

        事件类型与顺序保持与重构前完全一致：

        - ``model_started``：每次模型调用开始；
        - ``assistant_delta``：流式模型返回的文本增量；
        - ``model_usage``：本次模型调用的 token 用量；
        - ``tool_started`` / ``tool_finished``：每次工具执行前后；
        - ``assistant_completed``：最终回答与整轮累计 usage；
        - ``error``：模型异常或达到 max_steps。
        """

        bridge = EventBridge()
        owner = dict(checkpoint_owner or {})
        initial_state = self._build_initial_state(
            messages,
            additional_instructions,
            allowed_tool_names,
            owner,
        )
        thread_id = checkpoint_thread_id
        if self.checkpointer is not None and not thread_id:
            thread_id = f"agent:{uuid4().hex}"

        strategy = initial_state["strategy"]
        graph = self.plan_graph if strategy == "plan-and-execute" else self.react_graph
        if checkpoint_resume:
            if self.checkpointer is None or not thread_id:
                raise ValueError("恢复 Agent checkpoint 需要有效的 thread_id")
            # 两张图共享同一 checkpoint store。先通过任意一张图读取快照，
            # 再根据快照中的 strategy 选择正确拓扑。
            snapshot = await self.react_graph.aget_state(
                {"configurable": {"thread_id": thread_id}}
            )
            if snapshot.values:
                stored_strategy = snapshot.values.get("strategy")
                graph = (
                    self.plan_graph
                    if stored_strategy == "plan-and-execute"
                    else self.react_graph
                )

        # 后台执行 LangGraph；当前协程负责从队列中实时转发事件。
        if thread_id:
            bridge.emit(
                "checkpoint",
                {"thread_id": thread_id, "resumed": bool(checkpoint_resume)},
            )
        task = asyncio.create_task(
            self._execute_graph(
                initial_state,
                bridge,
                graph,
                thread_id=thread_id,
                resume=checkpoint_resume,
                owner=owner,
            )
        )
        try:
            async for event in bridge.iter_events():
                yield event
            # 队列关闭说明图任务已结束；await 会重新抛出节点中未捕获的异常。
            await task
        finally:
            # 如果调用方提前停止消费事件（break / 取消），必须取消后台图任务，
            # 避免留下无人管理的异步任务和连接资源。gather 还能取走任务异常，
            # 防止“Task exception was never retrieved”警告。
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def run(
        self,
        messages: List[Dict[str, Any]],
        *,
        additional_instructions: str = "",
        allowed_tool_names: Optional[Set[str]] = None,
        checkpoint_thread_id: Optional[str] = None,
        checkpoint_resume: bool = False,
        checkpoint_owner: Optional[Mapping[str, Any]] = None,
    ) -> str:
        """只返回最终文本，适合不关心中间事件的调用方。"""

        answer = ""
        event_stream = self.stream(
            messages,
            additional_instructions=additional_instructions,
            allowed_tool_names=allowed_tool_names,
            checkpoint_thread_id=checkpoint_thread_id,
            checkpoint_resume=checkpoint_resume,
            checkpoint_owner=checkpoint_owner,
        )
        try:
            async for event in event_stream:
                if event.type == "assistant_completed":
                    answer = event.data["content"]
                elif event.type == "error":
                    # 收到 error 事件后主动关闭异步生成器，确保 stream() 的
                    # finally 立即取消后台 LangGraph 任务并释放资源。
                    raise RuntimeError(event.data["message"])
        finally:
            await event_stream.aclose()
        return answer
