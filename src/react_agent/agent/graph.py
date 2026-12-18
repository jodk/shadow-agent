"""ReAct 循环的 LangGraph 拓扑定义。

本模块只负责“节点如何连接”，不包含模型调用或工具执行的具体逻辑。
把拓扑从节点实现中分离出来有两个好处：

1. 阅读者可以在一屏内看清完整控制流；
2. 节点单元测试不需要编译图，图结构测试也不需要真实模型和工具。

控制流
======

.. code-block:: text

    START
      |
      v
    prepare ──────────────> call_model
                                |
             +------------------+-------------------+
             |                  |                   |
       模型异常                 有 tool_calls        无 tool_calls
             |                  |                   |
             v                  v                   v
            END           execute_tools        complete
                                |                   |
                  +-------------+-------------+     v
                  |                           |    END
              step < max_steps          step >= max_steps
                  |                           |
                  v                           v
             call_model                limit_reached
                                              |
                                              v
                                             END

其中：

- 条件边函数是纯函数，只读取状态并返回目标分支名；
- 结束分支使用 LangGraph 的 ``END`` 哨兵；
- 每一步“模型 -> 工具 -> 模型”都会回到同一个 ``call_model`` 节点。
"""

from typing import Any

from langgraph.graph import END, START, StateGraph

from .nodes import AgentNodes
from .state import STATUS_FAILED, AgentState


# 条件边路由标签。集中定义为常量，避免字符串拼写错误散落在多处。
ROUTE_END = "end"
ROUTE_EXECUTE_TOOLS = "execute_tools"
ROUTE_COMPLETE = "complete"
ROUTE_CALL_MODEL = "call_model"
ROUTE_LIMIT_REACHED = "limit_reached"


def route_after_model(state: AgentState) -> str:
    """模型节点之后的路由判断。

    分支优先级：

    1. 模型调用失败（``status == failed`` 或有 ``error``）-> 结束图；
    2. 模型返回了工具调用请求 -> 进入工具执行节点；
    3. 否则模型已经给出普通文本回答 -> 进入收尾节点。

    这是一个纯函数，便于单元测试各个分支。
    """

    if state.get("status") == STATUS_FAILED or state.get("error"):
        return ROUTE_END
    if state.get("pending_tool_calls"):
        return ROUTE_EXECUTE_TOOLS
    return ROUTE_COMPLETE


def route_after_tools(state: AgentState) -> str:
    """工具节点之后的路由判断。

    与原 ``for step in range(1, max_steps + 1)`` 循环语义保持一致：

    - 第 ``max_steps`` 次模型调用请求的工具仍会真实执行（以防遗留副作用或
      需要回填结果），但执行完之后循环耗尽，进入 ``limit_reached`` 报错；
    - 未达到上限时回到模型节点开始下一步推理。
    """

    step = int(state.get("step", 0))
    max_steps = int(state.get("max_steps", 0))
    if step >= max_steps:
        return ROUTE_LIMIT_REACHED
    return ROUTE_CALL_MODEL


def build_react_graph(nodes: AgentNodes) -> Any:
    """使用 LangGraph ``StateGraph`` 构建并编译 ReAct 状态图。

    ``StateGraph(AgentState)`` 会根据 ``AgentState`` 的字段创建状态通道。
    每个 ``add_node`` 注册一个节点，``add_edge`` 注册确定性转移，
    ``add_conditional_edges`` 注册根据状态动态选择下一节点的分支。

    编译后的图可以重复调用：每次 ``ainvoke`` 都拥有独立的初始状态，
    运行时依赖（模型、工具）由 ``nodes`` 共享，本次运行的事件桥通过
    ``configurable`` 注入，因此支持并发处理多个对话请求。
    """

    graph: StateGraph = StateGraph(AgentState)

    # 注册节点：节点只是可调用对象，真正的业务逻辑位于 nodes.py。
    graph.add_node("prepare", nodes.prepare)
    graph.add_node("call_model", nodes.call_model)
    graph.add_node("execute_tools", nodes.execute_tools)
    graph.add_node("complete", nodes.complete)
    graph.add_node("limit_reached", nodes.limit_reached)

    # 入口固定为 prepare；prepare 完成后总是进入第一次模型调用。
    graph.add_edge(START, "prepare")
    graph.add_edge("prepare", "call_model")

    # 模型节点之后根据是否产生 tool_calls / 是否失败进行分支。
    graph.add_conditional_edges(
        "call_model",
        route_after_model,
        {
            ROUTE_EXECUTE_TOOLS: "execute_tools",
            ROUTE_COMPLETE: "complete",
            ROUTE_END: END,
        },
    )

    # 工具节点之后：要么回到模型继续推理，要么因达到步数上限而结束。
    graph.add_conditional_edges(
        "execute_tools",
        route_after_tools,
        {
            ROUTE_CALL_MODEL: "call_model",
            ROUTE_LIMIT_REACHED: "limit_reached",
        },
    )

    # 两个终止节点都汇入 END。
    graph.add_edge("complete", END)
    graph.add_edge("limit_reached", END)

    # compile() 返回可直接 ainvoke/astream 的编译图。
    # 当前不需要跨请求持久化中间状态，因此不挂 checkpointer；长任务的持久化
    # 由独立的 long_tasks 模块负责，两者保持解耦。
    return graph.compile()
