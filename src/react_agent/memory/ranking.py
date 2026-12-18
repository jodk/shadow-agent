"""会话记忆和能力目录共用的检索命中与排名融合。"""

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence


@dataclass
class MemoryHit:
    """一次检索命中，同时保存评分和原始消息。"""

    # dataclass 字段带有类型标注。创建对象时按字段顺序传值，
    # 也可以使用 MemoryHit(message_id=1, message=..., score=..., source=...)。
    message_id: int
    message: Dict[str, Any]
    score: float
    source: str


def reciprocal_rank_fusion(
    ranked_lists: Sequence[Sequence[MemoryHit]],
    k: int = 60,
    limit: Optional[int] = None,
) -> List[MemoryHit]:
    """使用 Reciprocal Rank Fusion 融合多路检索结果。

    RRF 不比较不同检索器的原始分数，而只使用名次：

        RRF(d) = sum(1 / (k + rank(d)))

    这样 BM25 的 rank 分数和向量余弦相似度不需要做额外归一化。
    ``rank`` 从 1 开始，多个检索器都命中的消息会得到累加分。
    """
    # 外层字典用消息 id 做 key，把同一条消息在多个检索器中的结果合并起来。
    fused: Dict[int, Dict[str, Any]] = {}
    sources: Dict[int, List[str]] = {}

    for ranked_list in ranked_lists:
        # enumerate(..., start=1) 同时得到排名和命中对象。
        # RRF 的 rank 从 1 开始，而不是 Python 常见的 0 开始。
        for rank, hit in enumerate(ranked_list, start=1):
            item = fused.setdefault(
                hit.message_id,
                {
                    "message": hit.message,
                    "score": 0.0,
                },
            )
            item["score"] += 1.0 / (k + rank)
            sources.setdefault(hit.message_id, []).append(hit.source)

    # sorted 返回新列表，不修改原始 fused 字典。
    # key=lambda ... 是匿名函数，用于告诉 sorted 如何计算排序键。
    ordered = sorted(
        fused.items(),
        key=lambda pair: (-pair[1]["score"], pair[0]),
    )
    # 列表推导式把排序后的键值对转换成 MemoryHit 对象列表。
    results = [
        MemoryHit(
            message_id=message_id,
            message=item["message"],
            score=item["score"],
            source="rrf:" + "+".join(sorted(set(sources[message_id]))),
        )
        for message_id, item in ordered
    ]
    return results[:limit] if limit is not None else results
