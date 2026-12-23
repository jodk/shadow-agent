"""离线演示：提交任务，重启 Runtime，接收原会话的终态通知。"""

import asyncio
import json
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, AsyncIterator
from unittest.mock import patch

from react_agent.config import AppConfig
from react_agent.factory import RuntimeAssembly, assemble_runtime
from react_agent.model import AssistantMessage, ModelResponse, ToolCall

SESSION = "demo"
SERVER = Path(__file__).resolve().with_name("server.py")


class LocalModel:
    """第一轮请求提交，第二轮只读调度回执，不参与轮询。"""

    async def complete(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> ModelResponse:
        """只在工具确实返回调度摘要时确认提交。"""
        if messages[-1]["role"] == "user":
            call = ToolCall(id="call-1", name="submit_job", arguments={})
            return ModelResponse(AssistantMessage(tool_calls=[call]))
        receipt = json.loads(messages[-1]["content"])
        job = receipt["value"]
        if not receipt["ok"]:
            raise RuntimeError(f"提交失败：{receipt['error']}")
        if not isinstance(job, dict) or job.get("status") != "SCHEDULED":
            raise RuntimeError("未收到调度摘要，请检查 MCP 返回的长任务声明")
        return ModelResponse(AssistantMessage(f"{job['taskId']} → {job['status']}"))


@asynccontextmanager
async def running(work: Path) -> AsyncIterator[RuntimeAssembly]:
    """只替换模型客户端；两次启动共用临时任务库和会话库。"""
    server = {
        "name": "reports",
        "transport": "stdio",
        "command": sys.executable,
        "args": ["-B", str(SERVER), str(work / "report.txt")],
        "namespace_tools": False,
        "reconnect": False,
    }
    config = AppConfig.model_validate({
        "models": {
            "active": "default",
            "presets": [{
                "id": "default",
                "name": "本地模型",
                "base_url": "http://localhost",
                "api_key": "unused",
                "model": "local",
            }],
        },
        "agent": {"memory_db": "memory.db", "vector_enabled": False},
        "tools": {"mcp_servers": [server]},
        "long_tasks": {
            "db_path": "tasks.db",
            "scan_interval_seconds": 0.1,
            "wakeup": {"first_delay_seconds": 0, "invoke_model": False},
        },
    })
    with patch("react_agent.factory.OpenAICompatibleClient", return_value=LocalModel()):
        built = await assemble_runtime(config, base_dir=work)
    try:
        await built.start()
        yield built
    finally:
        await built.close()


async def demo(work: Path) -> None:
    """等待真实调度状态而非固定休眠；第二次启动不重新提交。"""
    async with running(work) as built:
        answer = await built.runtime.run(
            [{"role": "user", "content": "生成一份报表"}],
            context={"session_id": SESSION, "conversation_id": SESSION},
            allowed_tool_names={"submit_job"},
        )
        print(answer, flush=True)
        while True:
            watch, = built.task_manager.list_tasks(conversation_id=SESSION, kind="WATCH")
            if watch["state"] == "RUNNING" and watch["stateVersion"] == 1:
                break
            if watch.get("terminalState"):
                raise RuntimeError(f"WATCH 提前结束：{watch['terminalState']}")
            await asyncio.sleep(0.1)

    # 模拟业务在宿主停机期间完成。只有 MCP 服务读取这份报表。
    report = work / "report.txt"
    report.write_text("共生成 3 条记录", encoding="utf-8")
    print("重启 Runtime，恢复 WATCH", flush=True)
    async with running(work) as built:
        while True:
            messages = built.memory.get_messages(SESSION)
            wakes = built.task_manager.list_tasks(conversation_id=SESSION, kind="WAKEUP")
            if messages and wakes and wakes[0]["state"] == "DONE":
                break
            await asyncio.sleep(0.1)
        message, = messages
        wake, = wakes
        if not (
            message["type"] == "async-task-terminal"
            and message["watchTaskId"] == watch["id"]
            and message["wakeupKey"] == wake["wakeupKey"]
            and message["proofChain"]
            and message["terminalState"] == "SUCCEEDED"
            and message["stateVersion"] == 2
            and message["evidence"]["result_ref"] == report.as_uri()
        ):
            raise RuntimeError("终态通知与原任务或报表不匹配")
        print(f"WAKEUP {wake['state']}（会话 {SESSION}）：{message['content']}")
        print(message["evidence"]["result_summary"])


if __name__ == "__main__":
    with TemporaryDirectory(prefix="long-task-") as tmp:
        asyncio.run(asyncio.wait_for(demo(Path(tmp).resolve()), timeout=30))
