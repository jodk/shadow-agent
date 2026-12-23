"""按配置路径和指纹装配、缓存及替换 Agent 运行实例。"""
from __future__ import annotations

import asyncio
import hashlib
import json
from collections import OrderedDict
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Mapping
from weakref import WeakValueDictionary

from ..config import AppConfig, load_config
from .lifecycle import AgentDefinition, AgentRuntime

Builder = Callable[..., Awaitable[Any]]


class AgentManager:
    """按配置指纹缓存 AgentRuntime，支持 reset/drop/clear 生命周期操作。"""

    def __init__(
        self,
        builder: Builder | None = None,
        *,
        config_loader: Callable[[Path], AppConfig] = load_config,
        max_size: int = 8,
    ) -> None:
        self.builder = builder or self._default_builder
        self.config_loader = config_loader
        self.max_size = max(1, int(max_size))
        # 每个路径只有一个在线版本。锁按路径隔离，慢 MCP 连接不阻塞其他配置，
        # 弱引用避免已经淘汰的路径永久占用锁表。
        self._cache: OrderedDict[Path, AgentRuntime] = OrderedDict()
        self._locks: WeakValueDictionary[Path, asyncio.Lock] = WeakValueDictionary()

    @staticmethod
    async def _default_builder(config: AppConfig, base_dir: Path, **kwargs: Any) -> Any:
        """延迟导入 factory，避免 runtime 与 factory 形成模块循环依赖。"""
        from ..factory import assemble_runtime
        return await assemble_runtime(config, base_dir, **kwargs)

    @staticmethod
    def _fingerprint(path: Path, config: AppConfig, overrides: Mapping[str, Any]) -> str:
        """计算配置内容、运行目录和运行时覆盖项的稳定 SHA-256。"""
        payload = {
            "path": str(path.resolve()),
            "content": path.read_bytes().decode("utf-8"),
            "config": config.model_dump(mode="json"),
            "overrides": dict(overrides),
        }
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode()
        return hashlib.sha256(encoded).hexdigest()

    async def build_unstarted(
        self, path: Path, config: AppConfig, fingerprint: str, **build_kwargs: Any,
    ) -> AgentRuntime:
        """装配但不启动、不放入缓存；热切换由调用方决定何时移交调度权。"""
        definition = AgentDefinition.from_config(
            config, config_path=path, base_dir=path.parent, fingerprint=fingerprint,
        )
        built = await self.builder(config, path.parent, **build_kwargs)
        runtime = getattr(built, "runtime", None)
        if runtime is None:
            runtime = AgentRuntime(
                built, definition=definition, config=config, registry=getattr(built, "registry", None),
            )
        else:
            runtime.definition = definition
        if hasattr(built, "definition"):
            built.definition = definition
        return runtime

    async def get(
        self,
        config_path: Path,
        *,
        refresh: bool = False,
        **build_kwargs: Any,
    ) -> AgentRuntime:
        """同路径串行构建；仅当新实例启动成功时发布并排空旧版本。"""
        path = Path(config_path).resolve()
        retired: list[AgentRuntime] = []
        async with self._locks.setdefault(path, asyncio.Lock()):
            cached = self._cache.get(path)
            reusable = (
                cached is not None
                and not refresh
                and not getattr(cached, "_stopping", False)
                and not getattr(cached, "_stopped", False)
            )
            # 固定版本以在线实例的策略为准，连配置文件也不重读。更新配置中途
            # 的缺失或语法错误只影响显式刷新，不影响在线请求。
            if (
                reusable
                and isinstance(cached, AgentRuntime)
                and not cached.config.runtime.refresh_on_change
            ):
                self._cache.move_to_end(path)
                return cached

            config = self.config_loader(path)
            policy = config.runtime
            fingerprint = self._fingerprint(path, config, build_kwargs)
            if (
                reusable
                and policy.cache_enabled
                and (not policy.refresh_on_change or cached.definition.fingerprint == fingerprint)
            ):
                self._cache.move_to_end(path)
                return cached

            runtime = await self.build_unstarted(path, config, fingerprint, **build_kwargs)
            try:
                await runtime.start()
            except BaseException:
                # 包括协程取消：只清理候选，既不删除旧缓存，也不吞掉启动异常。
                await runtime.stop()
                raise

            # 以下缓存变更不含 await，其他路径的 LRU 淘汰也不会观察到半成品。
            old = self._cache.pop(path, None)
            if old is not None and old is not runtime:
                retired.append(old)
            if policy.cache_enabled:
                self._cache[path] = runtime
                while len(self._cache) > min(self.max_size, policy.cache_max_size):
                    retired.append(self._cache.popitem(last=False)[1])

        # 排空不持有路径锁，新请求可以立即获取已就绪的新版本。
        for previous in retired:
            await previous.stop()
        return runtime

    create = get
    get_or_create = get

    async def reset(self, config_path: Path | None = None) -> None:
        """重置指定路径或全部实例，包括已经开始但尚未发布的构建。"""
        paths = (
            {Path(config_path).resolve()} if config_path is not None
            else set(self._cache).union(self._locks)
        )
        for path in paths:
            async with self._locks.setdefault(path, asyncio.Lock()):
                runtime = self._cache.pop(path, None)
            if runtime is not None:
                await runtime.stop()

    async def drop(self, config_path: Path) -> None:
        """删除指定配置路径下的所有缓存版本。"""
        await self.reset(config_path)

    async def clear(self) -> None:
        """释放并清空全部 AgentRuntime。"""
        await self.reset()

    def list(self) -> list[Dict[str, Any]]:
        """列出缓存实例的安全快照。"""
        return [runtime.health() for runtime in self._cache.values()]
