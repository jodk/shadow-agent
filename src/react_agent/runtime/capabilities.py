"""Skill 和工具的渐进式能力发现。

能力目录与聊天记忆分开建表、分开使用 Chroma collection，热切换时独立建索引。
每轮请求先由应用执行 BM25 与向量检索，
RRF 融合后只加载相关 Skill 和工具 Schema，从而减少模型输入 Token。
"""

import asyncio
import hashlib
import json
import logging
import re
import sqlite3
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence

from ..config import AgentConfig
from ..memory import reciprocal_rank_fusion
from ..memory.vector_store import ChromaVectorStore
from ..model import estimate_tokens
from ..skills import LoadedSkill
from ..tools import ToolRegistry


logger = logging.getLogger(__name__)
_catalog_path: ContextVar[Optional[Path]] = ContextVar("catalog_path", default=None)


@contextmanager
def isolated_catalog(path: Path) -> Iterator[None]:
    """只覆盖本次装配中的能力索引路径，不改变工厂传给会话库的路径。"""
    token = _catalog_path.set(path)
    try:
        yield
    finally:
        _catalog_path.reset(token)


@dataclass
class CapabilityDocument:
    # dataclass 会根据字段自动生成构造函数，字段顺序就是初始化参数顺序。
    capability_id: str
    kind: str
    name: str
    description: str
    search_text: str
    skill_name: Optional[str]
    tool_names: List[str]
    content_hash: str

    def metadata(self) -> Dict[str, Any]:
        # 返回一个新字典，供 SQLite JSON 字段和 Chroma metadata 使用。
        return {
            "skill_name": self.skill_name,
            "tool_names": self.tool_names,
        }


@dataclass
class CapabilityHit:
    message_id: int
    capability_id: str
    score: float
    source: str

    @property
    def message(self) -> Dict[str, Any]:
        # 复用通用 RRF 时，它只需要一个可随结果保留的 message 字段。
        return {"capability_id": self.capability_id}


@dataclass
class CapabilitySelection:
    skill_names: List[str]
    tool_names: List[str]
    skill_instructions: str
    skill_tokens: int
    tool_tokens: int


class CapabilityCatalog:
    """在 SQLite 中保存能力原文和 FTS5/BM25 索引。"""

    def __init__(
        self,
        path: Path,
        skills: Sequence[LoadedSkill],
        registry: ToolRegistry,
        vector_store: Optional[ChromaVectorStore] = None,
    ):
        self.path = str(_catalog_path.get() or path)
        # 轮换的向量集合可能还留有上上版内容，同步完成前只使用本版 BM25。
        self._vectors_ready = _catalog_path.get() is None
        # 字典推导式把 Skill 列表转换成“名称 -> Skill 对象”的索引。
        # 后续按名称查找时速度更快，也能避免重复遍历整个列表。
        self.skills = {item.name: item for item in skills}
        self.registry = registry
        self.vector_store = vector_store
        self.documents: Dict[str, CapabilityDocument] = {}
        self._initialize()
        self._build_documents()
        self._synchronize_sqlite()

    def _connect(self) -> sqlite3.Connection:
        # 每次操作创建一个独立连接。SQLite 连接不是普通字典，
        # row_factory 让查询结果既能按下标也能按列名读取。
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        return connection

    def _initialize(self) -> None:
        # ``with`` 会自动调用上下文管理器的进入和退出方法。
        # 对 sqlite3.Connection 来说，退出时会提交成功事务，异常时回滚。
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS capabilities (
                    rowid INTEGER PRIMARY KEY AUTOINCREMENT,
                    capability_id TEXT NOT NULL UNIQUE,
                    kind TEXT NOT NULL,
                    name TEXT NOT NULL,
                    description TEXT NOT NULL,
                    search_text TEXT NOT NULL,
                    metadata TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE VIRTUAL TABLE IF NOT EXISTS capabilities_fts USING fts5(
                    name,
                    description,
                    search_text,
                    content='capabilities',
                    content_rowid='rowid'
                );

                CREATE TRIGGER IF NOT EXISTS capabilities_ai
                AFTER INSERT ON capabilities BEGIN
                    INSERT INTO capabilities_fts(rowid, name, description, search_text)
                    VALUES (new.rowid, new.name, new.description, new.search_text);
                END;

                CREATE TRIGGER IF NOT EXISTS capabilities_ad
                AFTER DELETE ON capabilities BEGIN
                    INSERT INTO capabilities_fts(
                        capabilities_fts, rowid, name, description, search_text
                    )
                    VALUES (
                        'delete', old.rowid, old.name, old.description, old.search_text
                    );
                END;

                CREATE TRIGGER IF NOT EXISTS capabilities_au
                AFTER UPDATE ON capabilities BEGIN
                    INSERT INTO capabilities_fts(
                        capabilities_fts, rowid, name, description, search_text
                    )
                    VALUES (
                        'delete', old.rowid, old.name, old.description, old.search_text
                    );
                    INSERT INTO capabilities_fts(rowid, name, description, search_text)
                    VALUES (new.rowid, new.name, new.description, new.search_text);
                END;
                """
            )

    def _document(
        self,
        capability_id: str,
        kind: str,
        name: str,
        description: str,
        search_parts: Iterable[str],
        skill_name: Optional[str] = None,
        tool_names: Optional[List[str]] = None,
    ) -> CapabilityDocument:
        # 生成器表达式 ``part for part in ...`` 不会先创建中间列表，
        # join 会逐个读取它们并拼接成字符串。
        search_text = "\n".join(part for part in search_parts if part)
        content_hash = hashlib.sha256(search_text.encode("utf-8")).hexdigest()
        return CapabilityDocument(
            capability_id=capability_id,
            kind=kind,
            name=name,
            description=description,
            search_text=search_text,
            skill_name=skill_name,
            tool_names=list(tool_names or []),
            content_hash=content_hash,
        )

    def _build_documents(self) -> None:
        # ``self.skills.values()`` 返回字典中的所有 Skill 对象。
        for skill in self.skills.values():
            document = self._document(
                capability_id=f"skill:{skill.name}",
                kind="skill",
                name=skill.name,
                description=skill.description,
                search_parts=[
                    skill.name,
                    skill.description,
                    skill.when_to_use,
                    *skill.keywords,
                    *skill.tool_names,
                ],
                skill_name=skill.name,
                tool_names=skill.tool_names,
            )
            self.documents[document.capability_id] = document

        for item in self.registry.list():
            # 动态工具缓存不能进入跨请求共享的检索索引。
            if item.lazy_loaded:
                continue
            parameter_text = json.dumps(
                item.parameters,
                ensure_ascii=False,
                sort_keys=True,
            )
            document = self._document(
                capability_id=f"tool:{item.name}",
                kind="tool",
                name=item.name,
                description=item.description,
                search_parts=[
                    item.name,
                    item.description,
                    *item.keywords,
                    parameter_text,
                    item.skill_name or "",
                ],
                skill_name=item.skill_name,
                tool_names=[item.name],
            )
            self.documents[document.capability_id] = document

    def _synchronize_sqlite(self) -> None:
        changed = 0
        # 整个同步过程放在同一个 with 中，使多条 INSERT/DELETE 具备事务语义。
        with self._connect() as connection:
            # 集合/字典推导式适合把数据库查询结果整理成快速查找的字典。
            existing = {
                row["capability_id"]: row["content_hash"]
                for row in connection.execute(
                    "SELECT capability_id, content_hash FROM capabilities"
                )
            }
            current_ids = set(self.documents)
            removed_ids = set(existing) - current_ids
            for capability_id in removed_ids:
                connection.execute(
                    "DELETE FROM capabilities WHERE capability_id = ?",
                    (capability_id,),
                )
                changed += 1
            for document in self.documents.values():
                if existing.get(document.capability_id) == document.content_hash:
                    continue
                connection.execute(
                    """
                    INSERT INTO capabilities(
                        capability_id, kind, name, description, search_text,
                        metadata, content_hash, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(capability_id) DO UPDATE SET
                        kind = excluded.kind,
                        name = excluded.name,
                        description = excluded.description,
                        search_text = excluded.search_text,
                        metadata = excluded.metadata,
                        content_hash = excluded.content_hash,
                        updated_at = excluded.updated_at
                    """,
                    (
                        document.capability_id,
                        document.kind,
                        document.name,
                        document.description,
                        document.search_text,
                        json.dumps(document.metadata(), ensure_ascii=False),
                        document.content_hash,
                        time.time(),
                    ),
                )
                changed += 1
        logger.info(
            "capability_catalog_synchronized capability_count=%d changed_count=%d",
            len(self.documents),
            changed,
        )

    async def synchronize_vectors(self) -> None:
        """后台写入能力向量；失败时 BM25 路由仍可正常工作。"""
        if self.vector_store is None:
            return
        # 向量同步是优化任务，因此捕获异常后记录日志，不影响 BM25。
        try:
            await self.vector_store.sync_capabilities(list(self.documents.values()))
            self._vectors_ready = True
        except Exception as exc:
            logger.error("capability_vector_sync_failed type=%s", type(exc).__name__)

    def search_keyword(self, query: str, limit: int) -> List[CapabilityHit]:
        # SQLite FTS5 默认不会对中文做分词。英文/数字保留连续片段，
        # 中文使用完整片段和相邻双字片段，避免单字 OR 查询把无关能力误命中。
        tokens: List[str] = []
        for part in re.findall(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]+", query):
            if re.fullmatch(r"[\u4e00-\u9fff]+", part):
                if len(part) <= 1:
                    tokens.append(part)
                else:
                    tokens.extend(
                        [part, *(part[index:index + 2] for index in range(len(part) - 1))]
                    )
            else:
                tokens.append(part)
        # 保持顺序去重，避免长句重复片段放大某一条命中。
        tokens = list(dict.fromkeys(tokens))
        if not tokens or limit <= 0:
            return []
        match_query = " OR ".join(f'"{token.replace(chr(34), "")}"' for token in tokens)
        # 查询使用 ``?`` 占位符和参数元组，避免手工拼接用户输入造成 SQL 注入。
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT capabilities.rowid, capabilities.capability_id,
                       bm25(capabilities_fts) AS rank
                FROM capabilities_fts
                JOIN capabilities ON capabilities.rowid = capabilities_fts.rowid
                WHERE capabilities_fts MATCH ?
                ORDER BY rank
                LIMIT ?
                """,
                (match_query, limit),
            ).fetchall()
            if not rows:
                conditions = " OR ".join(["search_text LIKE ?"] * len(tokens))
                rows = connection.execute(
                    f"""
                    SELECT rowid, capability_id, 0.0 AS rank
                    FROM capabilities
                    WHERE {conditions}
                    ORDER BY rowid
                    LIMIT ?
                    """,
                    (*[f"%{token}%" for token in tokens], limit),
                ).fetchall()
        hits = [
            CapabilityHit(
                message_id=int(row["rowid"]),
                capability_id=str(row["capability_id"]),
                score=1.0 / (1.0 + max(float(row["rank"]), 0.0)),
                source="capability_bm25",
            )
            for row in rows
        ]
        logger.info(
            "capability_keyword_search query_token_count=%d hit_count=%d capability_ids=%s",
            len(tokens),
            len(hits),
            [hit.capability_id for hit in hits],
        )
        return hits

    async def search_vector(self, query: str, limit: int) -> List[CapabilityHit]:
        if not self._vectors_ready or self.vector_store is None or limit <= 0:
            return []
        # await 等待异步向量查询完成，同时把控制权交回事件循环。
        try:
            rows = await self.vector_store.search_capabilities(query, limit)
        except Exception:
            logger.exception("capability_vector_search_failed")
            return []
        hits = [
            CapabilityHit(
                message_id=index + 1_000_000,
                capability_id=str(row["capability_id"]),
                score=float(row["score"]),
                source="capability_vector",
            )
            for index, row in enumerate(rows)
        ]
        logger.info(
            "capability_vector_search hit_count=%d capability_ids=%s",
            len(hits),
            [hit.capability_id for hit in hits],
        )
        return hits


class CapabilityRouter:
    """执行 BM25 + 向量 + RRF，并按 Token 预算组装本轮能力。"""

    def __init__(
        self,
        catalog: CapabilityCatalog,
        registry: ToolRegistry,
        config: AgentConfig,
    ):
        self.catalog = catalog
        self.registry = registry
        self.config = config

    async def route(self, query: str) -> CapabilitySelection:
        # to_thread 把同步 BM25 查询放到线程中，避免阻塞异步 Web 服务。
        keyword_task = asyncio.to_thread(
            self.catalog.search_keyword,
            query,
            self.config.capability_keyword_limit,
        )
        vector_task = self.catalog.search_vector(
            query,
            self.config.capability_vector_limit,
        )
        # gather 并发等待多项异步任务，返回值按传入任务的顺序对应。
        keyword_hits, vector_hits = await asyncio.gather(keyword_task, vector_task)

        # 通用 RRF 以 message_id 去重，因此能力 id 需要先映射成稳定的整数。
        # enumerate 为可迭代对象附加从 1 开始的序号。
        ids = {
            capability_id: index
            for index, capability_id in enumerate(sorted(self.catalog.documents), start=1)
        }
        # 列表解包把两路结果合并成一个新列表。
        # 后台向量索引可能暂时保留已卸载的工具，不能据此恢复其权限。
        vector_hits = [hit for hit in vector_hits if hit.capability_id in ids]
        keyword_hits = [hit for hit in keyword_hits if hit.capability_id in ids]
        if vector_hits:
            # 向量库通常会返回 top-k，即使查询与所有能力都无关也会返回
            # 结果。最低分和相对分差共同决定本轮是否接受向量命中。
            # 这样不会把“最不相关的 top-1”误认为相关能力。
            best_score = max(hit.score for hit in vector_hits)
            minimum_score = max(
                self.config.capability_vector_min_score,
                best_score - self.config.capability_vector_score_gap,
            )
            vector_hits = [
                hit for hit in vector_hits if hit.score >= minimum_score
            ]
            logger.info(
                "capability_vector_relevance_filtered best_score=%.4f "
                "minimum_score=%.4f retained=%d",
                best_score,
                minimum_score,
                len(vector_hits),
            )
        for hit in [*keyword_hits, *vector_hits]:
            hit.message_id = ids[hit.capability_id]
        fused = reciprocal_rank_fusion(
            [keyword_hits, vector_hits],
            k=self.config.capability_rrf_k,
        )
        ranked_ids = [hit.message["capability_id"] for hit in fused]

        # 用户显式输入 ``/skill-name`` 时直接命中 Skill。该入口允许加载
        # ``disable-model-invocation`` 的 Skill，但仍要求 Skill 本身允许用户调用。
        explicit_skill = query.strip().split(maxsplit=1)[0] if query.strip().startswith("/") else ""
        explicit_name = explicit_skill[1:] if explicit_skill else ""
        explicit = self.catalog.skills.get(explicit_name) if explicit_name else None

        skill_names: List[str] = []
        if explicit is not None and explicit.user_invocable:
            skill_names.append(explicit.name)
        dynamic_tool_names: List[str] = []
        for capability_id in ranked_ids:
            document = self.catalog.documents.get(capability_id)
            if document is None:
                continue
            skill = self.catalog.skills.get(document.skill_name)
            if skill is not None and skill.name not in skill_names:
                # 直接命中工具和命中 Skill 采用同一策略。仅显式 /name 且允许
                # 用户调用时，禁止模型自动调用的 Skill 才会提前进入 skill_names。
                if skill.disable_model_invocation:
                    continue
                skill_names.append(skill.name)
            for tool_name in document.tool_names:
                if tool_name not in dynamic_tool_names:
                    dynamic_tool_names.append(tool_name)

        # 变量声明为 List[str] 只是类型提示，不会在运行时创建列表；
        # 真正创建列表的是右侧的 []。
        selected_skills: List[str] = []
        instruction_parts: List[str] = []
        skill_tokens = 0
        for skill_name in skill_names:
            if len(selected_skills) >= self.config.capability_skill_limit:
                break
            skill = self.catalog.skills.get(skill_name)
            if skill is None:
                continue
            instructions = skill.load_instructions()
            # f-string 用花括号把变量插入字符串，适合拼接结构化提示词。
            block = f'<skill name="{skill.name}">\n{instructions}\n</skill>'
            tokens = estimate_tokens(block)
            if skill_tokens + tokens > self.config.capability_skill_token_budget:
                continue
            selected_skills.append(skill_name)
            instruction_parts.append(block)
            skill_tokens += tokens

        always_names: List[str] = []
        configured_always = set(self.config.always_tools)
        for item in self.registry.list():
            if item.always_expose or item.name in configured_always:
                always_names.append(item.name)

        # 命中 Skill 时，其所属工具应该进入候选；然后再加入直接命中的工具。
        ranked_tools: List[str] = []
        for skill_name in selected_skills:
            for tool_name in self.catalog.skills[skill_name].tool_names:
                if tool_name not in ranked_tools:
                    ranked_tools.append(tool_name)
        for tool_name in dynamic_tool_names:
            if tool_name not in ranked_tools:
                ranked_tools.append(tool_name)

        selected_tools: List[str] = []
        tool_tokens = 0
        # 先放常驻工具，再放动态命中的工具。重复名称由下面的 if 跳过。
        for tool_name in [*always_names, *ranked_tools]:
            if tool_name in selected_tools:
                continue
            item = self.registry.get(tool_name)
            if item is None or item.lazy_loaded:
                continue
            # 常驻配置也不能越过 Skill 的调用策略。
            skill = self.catalog.skills.get(item.skill_name)
            if skill and skill.disable_model_invocation and skill.name not in selected_skills:
                continue
            tokens = estimate_tokens(item.openai_definition())
            is_always = tool_name in always_names
            dynamic_count = len([name for name in selected_tools if name not in always_names])
            # ``and`` 具有短路行为：只有 not is_always 为真时才继续判断后半段。
            if not is_always and dynamic_count >= self.config.capability_tool_limit:
                continue
            if not is_always and (
                tool_tokens + tokens > self.config.capability_tool_token_budget
            ):
                continue
            selected_tools.append(tool_name)
            tool_tokens += tokens

        logger.info(
            "capability_route_completed keyword_hits=%d vector_hits=%d fused_hits=%d "
            "selected_skills=%s selected_tools=%s skill_tokens=%d tool_tokens=%d",
            len(keyword_hits),
            len(vector_hits),
            len(fused),
            selected_skills,
            selected_tools,
            skill_tokens,
            tool_tokens,
        )
        return CapabilitySelection(
            skill_names=selected_skills,
            tool_names=selected_tools,
            skill_instructions="\n\n".join(instruction_parts),
            skill_tokens=skill_tokens,
            tool_tokens=tool_tokens,
        )
