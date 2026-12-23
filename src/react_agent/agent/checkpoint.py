"""普通 Agent 图的 LangGraph checkpoint 资源管理。

普通 Agent checkpoint 与长任务 WATCH/WAKEUP 状态使用不同数据库和连接。
这里保存 LangGraph 在各个 superstep 的状态快照，帮助 ReAct 和
Plan-and-Execute 在进程中断后从最近的图节点继续执行。
"""
from __future__ import annotations

from pathlib import Path

import aiosqlite
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver


class AgentCheckpointStore:
    """AsyncSqliteSaver 的应用级生命周期封装。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.connection: aiosqlite.Connection | None = None
        self.saver: AsyncSqliteSaver | None = None
        self._closed = False

    async def start(self) -> AsyncSqliteSaver:
        """创建独立 SQLite 连接并初始化 LangGraph 表结构。"""

        if self._closed:
            raise RuntimeError("Agent checkpoint store 已关闭")
        if self.saver is not None:
            return self.saver
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = await aiosqlite.connect(str(self.path))
        try:
            await self.connection.execute("PRAGMA journal_mode=WAL")
            await self.connection.execute("PRAGMA busy_timeout=5000")
            await self.connection.commit()
            self.saver = AsyncSqliteSaver(self.connection)
            await self.saver.setup()
        except BaseException:
            await self.connection.close()
            self.connection = None
            self.saver = None
            raise
        return self.saver

    async def close(self) -> None:
        """幂等关闭连接。"""

        self._closed = True
        connection, self.connection = self.connection, None
        self.saver = None
        if connection is not None:
            await connection.close()

    async def delete_thread(self, thread_id: str) -> None:
        """删除指定图运行实例的全部 checkpoint。"""

        if self.connection is None:
            return
        saver = AsyncSqliteSaver(self.connection)
        await saver.adelete_thread(thread_id)
