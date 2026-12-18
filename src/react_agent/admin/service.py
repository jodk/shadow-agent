"""单进程应用事务：隔离装配、调度交接和运行版本投影。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Iterator

import yaml
from starlette.datastructures import State

from ..config import AppConfig
from ..logging_config import configure_logging
from ..memory.vector_store import ChineseEmbeddingModel, ChromaVectorStore
from ..runtime import AgentManager, AgentRuntime
from ..runtime.capabilities import isolated_catalog
from . import store
from .models import AdminError

logger = logging.getLogger(__name__)


def _busy() -> AdminError:
    return AdminError(409, "RUNTIME_BUSY", "服务正在处理请求、调度任务或应用配置，请空闲后重试")


def _runtime_view(runtime: AgentRuntime, base: Path) -> dict[str, Any]:
    """按实际装配结果投影；不序列化插件对象、连接上下文、Schema 或正文。"""
    built = runtime.built
    registry = built.plugin_registry
    servers = [provider.config.name for provider in built.providers]
    plugins: list[dict[str, Any]] = []
    roots: list[tuple[Path, dict[str, Any]]] = []
    for name in registry.names() if registry is not None else []:
        plugin = registry.get(name)
        row: dict[str, Any] = {"name": name, "enabled": plugin.enabled, "tools": [], "skills": [],
               "mcp": [], "hooks": [], "prompts": []}
        plugins.append(row)
        if not plugin.enabled:
            continue
        row["tools"] = [tool.name for tool in plugin.tools]
        row["hooks"] = sorted(plugin.hooks)
        row["prompts"] = [section.name for section in plugin.prompt_sections]
        for server in plugin.mcp_servers:
            if isinstance(server, dict):
                if server.get("enabled", True) and server["name"] in servers:
                    row["mcp"].append(server["name"])
            elif server.enabled and server.name in servers:
                row["mcp"].append(server.name)
        for directory in plugin.skill_directories:
            roots.append(((base / directory).resolve(), row))

    skills = []
    for skill in built.skills:
        source = "inline"
        if skill.source_path is not None:
            path = skill.source_path.resolve()
            source = str(path.parent)
            for root, owner in roots:
                if path.is_relative_to(root):
                    source = f"plugin:{owner['name']}"
                    owner["skills"].append(skill.name)
                    break
        skills.append({
            "name": skill.name, "description": skill.description, "source": source,
            "user_invocable": skill.user_invocable,
            "disable_model_invocation": skill.disable_model_invocation,
        })
    return {
        "model": runtime.config.model.model,
        "tools": [item.name for item in runtime.registry.list_tools()],
        "skills": skills, "plugins": plugins, "mcp": servers,
    }


@dataclass
class _Version:
    """一版运行资源；SQLite 能力索引跟随版本回收，业务库始终复用原路径。"""

    runtime: AgentRuntime
    directory: TemporaryDirectory
    bank: int
    sync_task: asyncio.Task[None] | None = None

    async def close(self) -> None:
        """等后台索引写入完全结束，下一次应用才可复用该向量集合。"""
        try:
            if self.sync_task is not None:
                await asyncio.gather(self.sync_task, return_exceptions=True)
        finally:
            try:
                await self.runtime.stop()
            finally:
                self.directory.cleanup()


class RuntimeSlot:
    """仅在 ASGI 事件循环内访问，检查与计数之间没有 await，不排队等待应用。"""

    def __init__(self, path: Path, state: State) -> None:
        self.path = path
        self.state = state
        self.active_requests = 0
        self.applying = False
        self._version: _Version | None = None
        self._builder = AgentManager()
        self._memory_vectors: ChromaVectorStore | None = None

    @property
    def current(self) -> AgentRuntime:
        """没有完整生产运行时的嵌入模式不开放管理权限。"""
        if self._version is None:
            raise AdminError(403, "FORBIDDEN", "当前未启用管理服务")
        return self._version.runtime

    @contextmanager
    def request(self) -> Iterator[None]:
        """由 ASGI 路由持有至响应结束，涵盖路由检索、流式输出和最终落库。"""
        if self.applying:
            raise _busy()
        self.active_requests += 1
        try:
            yield
        finally:
            self.active_requests -= 1

    async def start(self) -> None:
        """固定启动文件的实际字节版本；仅首次启动准备共享的会话向量服务。"""
        raw, revision = store.read_config(self.path)
        config = AppConfig.model_validate(yaml.safe_load(raw))
        base = self.path.parent
        configure_logging(config.logging, base)
        if config.agent.vector_enabled:
            data = (base / config.agent.memory_db).parent
            model = config.agent.embedding_model
            embedding = ChineseEmbeddingModel(
                model_name=model, model_path=data / "models" / model.replace("/", "--"),
                device=config.agent.embedding_device,
            )
            self._memory_vectors = ChromaVectorStore(data / "chroma", embedding)
        version = await self._build(config, revision, bank=0)
        try:
            await version.runtime.start()
            self._publish(version)
        except BaseException:
            await version.close()
            raise

    async def close(self) -> None:
        """关闭的是最后发布的版本，而非 lifespan 启动时捕获的旧引用。"""
        version, self._version = self._version, None
        if version is not None:
            await version.close()

    async def _build(self, config: AppConfig, revision: str, bank: int) -> _Version:
        vectors = self._memory_vectors
        # 仅复用会话向量；两个能力集合交替使用，避免写入上一个版本的索引。
        capabilities = None if vectors is None else ChromaVectorStore(
            vectors.persist_directory, vectors.embedding_model, collection_name=f"capabilities-{bank}",
        )
        directory = TemporaryDirectory(prefix="react-agent-catalog-")
        try:
            with isolated_catalog(Path(directory.name) / "catalog.db"):
                runtime = await self._builder.build_unstarted(
                    self.path, config, revision, memory_path=self.path.parent / config.agent.memory_db,
                    memory_vector_store=vectors, capability_vector_store=capabilities,
                )
            return _Version(runtime, directory, bank)
        except BaseException:
            directory.cleanup()
            raise

    def _publish(self, version: _Version) -> None:
        """闸内同步发布，不在多个属性切换之间让出事件循环。"""
        runtime = version.runtime
        built, agent = runtime.built, runtime.config.agent
        if version.sync_task is None:
            version.sync_task = asyncio.create_task(built.capability_catalog.synchronize_vectors())
        state = self.state
        state.runtime = runtime
        state.agent = runtime.agent
        state.mcp_providers = built.providers
        state.capability_router = built.capability_router
        state.memory = runtime.memory
        state.task_store = built.task_store
        state.task_manager = built.task_manager
        state.wakeup_adapter = built.wakeup_adapter
        state.memory_recent_limit = agent.recent_messages
        state.memory_keyword_limit = agent.keyword_memory_limit
        state.memory_vector_limit = agent.vector_memory_limit
        state.memory_fused_limit = agent.fused_memory_limit
        state.memory_rrf_k = agent.rrf_k
        state.memory_cross_session = agent.cross_session_memory
        self._version = version

    def _read_current(self) -> tuple[bytes, str]:
        raw, revision = store.read_config(self.path)
        if revision != self.current.definition.fingerprint:
            raise AdminError(409, "REVISION_CONFLICT", "磁盘配置与运行版本不一致，请先核对并重启服务")
        return raw, revision

    def project(self) -> dict[str, Any]:
        """只读投影，不重新装配、不恢复任务。"""
        raw, revision = self._read_current()
        return {"revision": revision, "config": store.public_config(raw),
                "runtime": _runtime_view(self.current, self.path.parent)}

    async def apply(self, body: dict[str, Any]) -> dict[str, Any]:
        """全流程独占，失败时先撤销候选并归还调度权，再允许原业务继续。"""
        if self.applying or self.active_requests or self.current.busy:
            raise _busy()
        if body.get("confirm") is not True:
            raise AdminError(403, "FORBIDDEN", "请确认保存并应用的风险")
        if (body.keys() != {"baseRevision", "changes", "confirm"}
                or not isinstance(body["baseRevision"], str) or not isinstance(body["changes"], dict)):
            raise AdminError(422, "INVALID_CONFIG", "请提交配置版本及完整配置")
        raw, revision = self._read_current()
        if body["baseRevision"] != revision:
            raise AdminError(412, "REVISION_CONFLICT", "配置版本已过期，请刷新后重新提交")
        candidate = store.prepare_config(self.path, raw, body["changes"])
        try:
            config = AppConfig.model_validate(yaml.safe_load(candidate))
        except (ValueError, yaml.YAMLError):
            raise AdminError(422, "INVALID_CONFIG", "请检查配置字段及环境变量引用") from None

        old = self.current
        manager = old.built.task_manager
        if manager is not None and not manager.try_pause():
            raise _busy()
        self.applying = True
        try:
            if manager is not None:
                try:
                    manager.check_dependencies(old.config, config)
                except ValueError:
                    raise AdminError(409, "TASK_DEPENDENCY", "请先完成或取消依赖该连接或插件的任务") from None
            return await self._replace(raw, candidate, config)
        finally:
            try:
                if manager is not None and self.current is old:
                    manager.resume()
            finally:
                self.applying = False

    async def _replace(self, raw: bytes, candidate: bytes, config: AppConfig) -> dict[str, Any]:
        previous = self._version
        assert previous is not None
        revision = hashlib.sha256(candidate).hexdigest()
        version = None
        committing = False
        try:
            version = await self._build(config, revision, 1 - previous.bank)
            manager = version.runtime.built.task_manager
            result = {"revision": revision, "config": store.public_config(candidate),
                      "runtime": _runtime_view(version.runtime, self.path.parent)}
            # 在落盘前验证响应可编码；不能因插件提供非法元数据而出现已写却报错。
            json.dumps(result, ensure_ascii=False, allow_nan=False).encode()
            self._read_current()
            committing = True
            store.commit_config(self.path, raw, candidate)
            # 提交后先完成候选资源初始化，不恢复任务，避免出现第二套调度。
            await version.runtime.start(restore_tasks=False)
            self._publish(version)
            if manager is not None:
                manager.resume()
        except BaseException as exc:
            try:
                if committing:
                    self._publish(previous)
                    # 也覆盖 replace 之后 fsync 失败；绝不将外部并发编辑覆盖为旧版本。
                    if candidate != raw and self.path.read_bytes() == candidate:
                        store.restore_config(self.path, raw)
            except Exception:
                raise AdminError(500, "ROLLBACK_FAILED", "恢复配置失败，请停服核对配置及备份") from None
            finally:
                if version is not None:
                    await self._retire(version)
            if not isinstance(exc, Exception) or isinstance(exc, AdminError):
                raise
            if committing:
                raise AdminError(500, "COMMIT_FAILED", "配置提交或切换失败，原版本已保留") from None
            raise AdminError(500, "BUILD_FAILED", "候选构造失败，请检查插件、Skill 和 MCP 连接") from None
        await self._retire(previous)
        return result

    @staticmethod
    async def _retire(version: _Version) -> None:
        """客户端断开也要等待资源回收完成；清理失败不得撤销已经发布的版本。"""
        cleanup = asyncio.create_task(version.close())
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            await asyncio.gather(cleanup, return_exceptions=True)
            raise
        except Exception as exc:
            logger.warning("runtime_cleanup_failed type=%s", type(exc).__name__)
