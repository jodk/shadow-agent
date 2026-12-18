"""模型调用适配器。

Agent 核心只关心“给我一次完整的 ``ModelResponse``”，但不同模型实现可能：

- 同时实现 ``stream()`` 和 ``complete()``（例如真实 OpenAI 兼容客户端）；
- 只实现 ``complete()``（例如旧测试替身或简单自定义模型）。

把这段兼容分支放进独立适配器后，LangGraph 节点代码可以保持单一职责，
不需要关心模型是否支持流式输出。
"""

from inspect import isawaitable
from typing import Any, Awaitable, Callable, Dict, List, Optional

from ..model import ChatModel, ModelResponse, TokenUsage


class ModelInvoker:
    """统一封装模型的流式与非流式调用。"""

    def __init__(self, model: ChatModel):
        self._model = model

    async def invoke(
        self,
        messages: List[Dict[str, Any]],
        tools: List[Dict[str, Any]],
        *,
        on_delta: Optional[Callable[[str], Optional[Awaitable[None]]]] = None,
    ) -> ModelResponse:
        """调用模型并返回最终响应。

        参数
        ----
        messages:
            OpenAI chat 格式的完整对话，包含 system 消息。
        tools:
            本轮允许模型使用的 OpenAI tools Schema。
        on_delta:
            可选回调。模型走流式接口时，每收到一段文本增量就立即回调，
            节点可借此实时发射 ``assistant_delta`` 事件。

        实现细节
        --------
        优先使用模型的 ``stream()`` 接口，以保持逐字输出的用户体验；
        如果模型对象根本没有提供 ``stream`` 属性，则回退到 ``complete()``。
        模型在流式过程中返回的 ``ModelStreamEvent.response`` 才是最终
        ``ModelResponse``（包含完整文本、工具调用和 usage），必须等到流结束
        后才能用于写回对话历史。
        """

        stream_method = getattr(self._model, "stream", None)
        if callable(stream_method):
            final_response: Optional[ModelResponse] = None
            # ``async for`` 逐个消费模型流事件；每个 delta 都可以立刻通知外层。
            stream = stream_method(messages, tools)
            try:
                async for event in stream:
                    if event.delta and on_delta is not None:
                        # 保留同步回调兼容性，异步监听器与流共享生命周期及取消信号。
                        pending = on_delta(event.delta)
                        if isawaitable(pending):
                            await pending
                    if event.response is not None:
                        final_response = event.response
            finally:
                # 回调报错或消费方提前退出时，主动释放模型流占用的连接。
                close = getattr(stream, "aclose", None)
                if callable(close):
                    await close()
            if final_response is None:
                raise RuntimeError("模型流式响应没有返回最终结果")
            return final_response

        # 兼容只实现 complete() 的自定义模型或测试替身。
        return await self._model.complete(messages, tools)

    @staticmethod
    def response_usage(response: ModelResponse) -> TokenUsage:
        """读取响应中的 usage，兼容异常实现返回 ``None`` 的情况。

        正常情况下 ``ModelResponse.usage`` 总是 ``TokenUsage``；这里做一次
        防御性处理，避免第三方模型实现忘记设置 usage 导致节点崩溃。
        """

        return response.usage if response.usage is not None else TokenUsage()
