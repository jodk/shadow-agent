"""LangGraph Agent 的状态定义与状态工具。

本模块是一份“数据契约”：它只说明事件循环中各个节点会读写哪些字段，
不负责调用模型、执行工具或决定节点连接关系。节点、图和运行时都依赖这份
契约，而不是互相依赖对方的内部实现。

设计约定：

1. 状态字段尽量使用可 JSON 序列化的基础类型（dict / list / str / int / bool），
   这样以后接入 LangGraph Checkpointer 时无需额外转换。
2. LangGraph 默认会对节点返回的字段做“浅覆盖”。因此节点修改列表时应该先
   复制列表，再返回完整的新列表，避免意外修改其他分支或调用方持有的数据。
3. 状态里只保存“业务数据”，不保存模型客户端、工具注册表等运行时依赖；
   依赖通过节点构造函数注入，这样状态本身更容易测试和持久化。
"""

from typing import Any, Dict, List, Optional, TypedDict

from ..model import TokenUsage


# 运行状态常量。使用字符串常量而不是布尔值，方便日志和未来扩展更多状态。
STATUS_RUNNING = "running"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"


class AgentState(TypedDict, total=False):
    """在 LangGraph 各节点之间流转的 Agent 状态。

    ``TypedDict`` 只是静态类型提示：它让 IDE 和类型检查器知道字段名称，
    但 Python 运行时仍然是一个普通 dict。``total=False`` 表示所有字段都可选，
    因此每个节点只需要返回自己修改过的字段，不需要重复回传整个状态。
    """

    # ------------------------------------------------------------------
    # 本轮调用的输入（由 AgentEngine.stream() 写入初始状态）
    # ------------------------------------------------------------------
    # 调用方传入的历史消息（OpenAI chat 格式），不包含 system 消息。
    messages: List[Dict[str, Any]]
    # 能力路由命中 Skill 后附加到本轮 system 提示词中的说明。
    additional_instructions: str
    # 本轮允许暴露给模型的工具名；None 表示暴露全部工具。
    # 这里用 list 而不是 set，保持状态可 JSON 序列化。
    allowed_tool_names: Optional[List[str]]
    # Agent 的基础 system 提示词。
    system_prompt: str
    # 执行阶段允许的最大模型调用次数，防止模型无限调用工具；规划调用不计入。
    max_steps: int
    # ``react`` 保持原有循环；``plan-and-execute`` 先生成有限计划，再逐步执行。
    strategy: str
    # 计划最多允许的步骤数，防止规划模型返回超长计划。
    max_plan_steps: int

    # ------------------------------------------------------------------
    # prepare 节点生成
    # ------------------------------------------------------------------
    # 实际发送给模型的完整消息列表，第一项是 system 消息。
    conversation: List[Dict[str, Any]]
    # 当前允许暴露给模型的 OpenAI tools Schema。
    tool_definitions: List[Dict[str, Any]]

    # ------------------------------------------------------------------
    # 运行过程
    # ------------------------------------------------------------------
    # 已经完成的模型调用次数，从 1 开始计数。
    step: int
    # 本轮运行累计 token 用量（所有模型步骤之和）。
    usage: Dict[str, Any]
    # 最近一次模型响应中尚未执行的工具调用，格式为
    # [{"id": str, "name": str, "arguments": Dict[str, Any]}]。
    pending_tool_calls: List[Dict[str, Any]]
    # 最近一次模型返回的文本内容，用于最终回答节点。
    last_assistant_content: str
    # Plan-and-Execute 专用字段。计划正文只保存短文本，便于检查点序列化。
    plan: List[str]
    plan_index: int
    plan_results: List[Dict[str, Any]]
    # planning / executing / synthesizing；ReAct 模式不依赖此字段。
    planning_phase: str

    # checkpoint 恢复校验信息，不会注入模型提示词。
    checkpoint_user_id: str
    checkpoint_session_id: str
    checkpoint_conversation_id: str

    # ------------------------------------------------------------------
    # 结束状态
    # ------------------------------------------------------------------
    final_answer: str
    status: str
    error: str


def empty_usage() -> Dict[str, Any]:
    """创建一份全零的 Token 用量字典。

    每次运行都返回新字典，避免多个并发请求共享同一个可变对象。
    """

    return TokenUsage().as_dict()


def add_usage(current: Optional[Dict[str, Any]], delta: TokenUsage) -> Dict[str, Any]:
    """把一次模型调用的用量累加到当前累计值，并返回新的字典。

    参数
    ----
    current:
        状态中已有的累计 usage；首次调用时可能是 ``None``。
    delta:
        本次模型调用返回的 :class:`TokenUsage`。

    返回
    ----
    新的 usage 字典。不原地修改 ``current``，符合函数式更新状态的习惯，
    也避免 LangGraph 节点之间因为共享可变对象产生隐蔽耦合。
    """

    existing = current or {}
    prompt_tokens = int(existing.get("prompt_tokens", 0)) + delta.prompt_tokens
    completion_tokens = (
        int(existing.get("completion_tokens", 0)) + delta.completion_tokens
    )
    total_tokens = int(existing.get("total_tokens", 0)) + delta.total_tokens
    estimated = bool(existing.get("estimated", False)) or delta.estimated
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "estimated": estimated,
    }
