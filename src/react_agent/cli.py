"""命令行入口：``python -m react_agent ...``。"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sqlite3
from contextlib import aclosing, closing
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import uvicorn

from .config import load_config
from .factory import build_runtime
from .logging_config import configure_logging
from .long_tasks.payload import public_payload
from .runtime import AgentManager, RuntimeContext


logger = logging.getLogger(__name__)


async def _chat(config_path: Path, message: str = "") -> None:
    """运行一次性或交互式终端聊天。"""
    # async def 定义协程函数；它必须由 await 或 asyncio.run 驱动。
    config = load_config(config_path)
    configure_logging(config.logging, config_path.resolve().parent)
    logger.info("cli_chat_started config_path=%s", config_path.resolve())
    manager = AgentManager(config_loader=lambda _: config)
    runtime = await manager.get(config_path)
    history = []
    try:
        while True:
            # 有命令行 message 时使用该消息，否则等待用户输入。
            question = message or (await asyncio.to_thread(input, "You> ")).strip()
            if not question:
                break
            history.append({"role": "user", "content": question})
            # await 等待能力路由完成；selection 决定本轮暴露哪些工具。
            selection = await runtime.built.capability_router.route(question)
            current = RuntimeContext(
                request_id=uuid4().hex, session_id="cli", conversation_id="cli",
                selected_skills=list(selection.skill_names), exposed_tools=list(selection.tool_names),
            )
            events = runtime.stream(
                history, context=current,
                additional_instructions=selection.skill_instructions,
                allowed_tool_names=set(selection.tool_names),
            )
            async with aclosing(events):
                async for event in events:
                    if event.type == "tool_started":
                        print(
                            f"[tool] {event.data['name']} "
                            f"{json.dumps(public_payload(event.data['arguments']), ensure_ascii=False)}"
                        )
                    elif event.type == "tool_finished":
                        print(
                            f"[tool result] {json.dumps(public_payload(event.data), ensure_ascii=False)}"
                        )
                    elif event.type == "assistant_completed":
                        answer = event.data["content"]
                        print(f"Agent> {answer}")
                        history.append({"role": "assistant", "content": answer})
                    elif event.type == "error":
                        print(f"[error] {event.data['message']}")
            if message:
                break
    finally:
        await runtime.stop()
        logger.info("cli_chat_stopped")


async def _tools(config_path: Path) -> None:
    """列出配置加载后实际注册的工具。"""
    config = load_config(config_path)
    configure_logging(config.logging, config_path.resolve().parent)
    logger.info("cli_tools_started config_path=%s", config_path.resolve())
    # 工具装配需要建立能力索引。只在临时目录建立索引，避免查询修改真实的
    # 会话和能力目录；不打开长任务库，也不执行 start/restore。
    config.long_tasks.enabled = False
    with TemporaryDirectory(prefix="react-tools-") as directory:
        runtime = await build_runtime(
            config, config_path.resolve().parent, memory_path=Path(directory) / "memory.db",
        )
        try:
            for item in runtime.registry.list_tools():
                print(f"{item.name}: {item.description}")
        finally:
            await runtime.stop()
            logger.info("cli_tools_stopped")


async def _tasks(config_path: Path) -> None:
    """查询当前持久化的长任务。"""
    config = load_config(config_path)
    if not config.long_tasks.enabled:
        print("Long tasks are disabled.")
        return
    path = config_path.resolve().parent / config.long_tasks.db_path
    if not path.is_file():
        return
    # SQLiteTaskStore 构造时会初始化表和索引。纯查询改用只读连接，既不创建
    # 数据库，也不加载模型、插件、MCP 或调度器；输出字段保持旧 CLI 契约。
    fields = ("id", "kind", "state", "terminalState", "family", "taskKey", "watchTool", "nextCheckAt")
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
        for kind, raw in db.execute("SELECT kind, data_json FROM tasks ORDER BY created_at, id"):
            task = json.loads(raw)
            task["kind"] = kind or task.get("kind") or "WATCH"
            summary = {key: task.get(key) for key in fields}
            print(json.dumps(public_payload(summary), ensure_ascii=False))


def main() -> None:
    """解析命令行参数并分派到 chat、tools 或 serve。"""
    # argparse 将命令行参数解析成 Namespace 对象，属性名来自 add_argument。
    parser = argparse.ArgumentParser(description="Learning ReAct Agent")
    parser.add_argument("--config", default="config.yaml")
    subparsers = parser.add_subparsers(dest="command", required=True)
    chat = subparsers.add_parser("chat", help="Chat in the terminal")
    chat.add_argument("message", nargs="?", default="")
    subparsers.add_parser("tools", help="List configured tools")
    subparsers.add_parser("tasks", help="List persisted long tasks")
    serve = subparsers.add_parser("serve", help="Start the web server")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    config_path = Path(args.config)

    if args.command == "serve":
        from .api import create_app

        # uvicorn 是运行 ASGI/FastAPI 应用的 Web 服务器。
        config = load_config(config_path)
        configure_logging(config.logging, config_path.resolve().parent)
        logger.info(
            "cli_server_starting config_path=%s host=%s port=%d",
            config_path.resolve(),
            args.host,
            args.port,
        )
        # 管理权限依赖真实 TCP 对端。即使来自本机，也不采信代理转发的客户端地址。
        uvicorn.run(
            create_app(config_path=config_path), host=args.host, port=args.port,
            proxy_headers=False,
        )
    elif args.command == "tools":
        asyncio.run(_tools(config_path))
    elif args.command == "tasks":
        asyncio.run(_tasks(config_path))
    else:
        # asyncio.run 创建事件循环，用于执行最外层 async 函数。
        asyncio.run(_chat(config_path, args.message))


if __name__ == "__main__":
    main()
