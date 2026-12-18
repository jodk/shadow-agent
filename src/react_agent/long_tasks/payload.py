"""MCP 载荷的解包、公开投影和规范化散列。

解析和证明链使用原始业务数据。只有即将送给模型的副本才做脱敏，不能拿
裁剪后的摘要重算合同或终态证明，否则同一份任务将无法离线复核。
"""
from __future__ import annotations

import json
import re
from collections import deque
from collections.abc import Iterable, Iterator
from hashlib import sha256
from typing import Any


def decode_json_maybe(value: Any, *, max_depth: int = 4) -> Any:
    """有限次解开 JSON 文本套壳；普通文本和非 JSON 内容保持原样。"""
    current = value
    for _ in range(max_depth):
        if not isinstance(current, str):
            return current
        text = current.strip()
        if not text or text[0] not in "[{\"":
            return current
        try:
            decoded = json.loads(text)
        except (TypeError, ValueError, RecursionError):
            return current
        if decoded == current:
            return current
        current = decoded
    return current


def to_plain_data(value: Any, *, max_depth: int = 10) -> Any:
    """兼容不同版本的 SDK 对象，优先按别名保留 ``_meta`` 等协议字段。"""
    if max_depth <= 0:
        return value
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        for kwargs in (
            {"by_alias": True, "exclude_none": True},
            {"by_alias": True},
            {},
        ):
            try:
                return to_plain_data(model_dump(**kwargs), max_depth=max_depth - 1)
            except TypeError:
                continue
            except Exception:
                break
    as_dict = getattr(value, "dict", None)
    if callable(as_dict):
        try:
            return to_plain_data(as_dict(by_alias=True, exclude_none=True), max_depth=max_depth - 1)
        except Exception:
            # 某些旧 SDK 只提供不兼容的 dict 方法，按普通对象继续降级。
            return str(value)
    if isinstance(value, dict):
        return {str(key): to_plain_data(item, max_depth=max_depth - 1) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [to_plain_data(item, max_depth=max_depth - 1) for item in value]
    return str(value)


def decode_structured(value: Any) -> Any:
    """先将 SDK 容器转为普通数据，再尝试解开最外层的 JSON 文本。"""
    plain = to_plain_data(value)
    return decode_json_maybe(plain)


def is_mcp_error(value: Any) -> bool:
    """检查 MCP 调用及常见返回包装，不把业务状态 FAILED 当成工具调用错误。"""
    return any(
        item.get("isError") or item.get("is_error")
        for item in iter_nested_dicts(value, child_keys=MCP_RESULT_KEYS)
    )


MCP_RESULT_KEYS = {"structuredContent", "structured_content", "data", "result", "content", "text"}


# 统一比较 camelCase、snake_case 和 HTTP 头名。整个连接/凭据容器都不能
# 下发，不能只过滤 Authorization 而留下自定义头、密文或进程环境。
_PRIVATE_FIELDS = {
    "auth", "authorization", "cookie", "setcookie", "env", "envref", "headers",
    "headerssealed", "headernames", "connctx", "connctxsummary", "connectionregistration",
    "connectioncontext", "connection", "credentialssealed", "secretkey", "onbehalfof",
    "credentials", "credential", "privatekey", "password", "passwd", "apikey",
    "secret", "token", "checksumcontent", "admin", "adminversion",
}


def _private_field(key: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]", "", key.lower())
    return (
        key.lower().startswith("_meta")
        or normalized in _PRIVATE_FIELDS
        or normalized.startswith("xapikey")
        or normalized.endswith((
            "token", "secret", "password", "apikey", "authorization", "headers", "credentials",
        ))
    )


def public_payload(value: Any, *, max_depth: int = 10) -> Any:
    """构造不含私密字段的副本；MCP 的 content 文本也可能是多层 JSON。

    到达深度上限直接省略，不能返回未经检查的子树。文本块清理后仍为文本，
    没有敏感字段时连缩进、转义和外层引号也保持原样。未知对象不使用 repr，
    因为对象字符串可能包含整个连接信息。
    """
    if max_depth <= 0:
        return "…"
    if isinstance(value, dict):
        return {
            key: public_payload(item, max_depth=max_depth - 1)
            for key, item in value.items()
            if isinstance(key, str) and not _private_field(key)
        }
    if isinstance(value, (list, tuple)):
        return [public_payload(item, max_depth=max_depth - 1) for item in value]
    if isinstance(value, str):
        # 每次只解开一层，防止多次 JSON 编码绕过过滤或清理后丢失外层引号。
        decoded = decode_json_maybe(value, max_depth=1)
        if decoded != value:
            clean = public_payload(decoded, max_depth=max_depth - 1)
            if clean != decoded:
                return json.dumps(clean, ensure_ascii=False)
        return value
    return value if isinstance(value, (int, float, bool)) else None


def iter_nested_dicts(
    value: Any,
    *,
    max_depth: int = 8,
    max_nodes: int = 5000,
    child_keys: set[str] | None = None,
) -> Iterator[dict[str, Any]]:
    """按广度优先遍历嵌套字典及 JSON 文本块，浅层字段优先，并限制搜索规模。"""
    root = decode_structured(value)
    queue: deque[tuple[Any, int]] = deque([(root, 0)])
    seen: set[int] = set()
    visited = 0
    while queue and visited < max_nodes:
        current, depth = queue.popleft()
        current = decode_json_maybe(current)
        if isinstance(current, dict):
            identity = id(current)
            if identity in seen:
                continue
            seen.add(identity)
            visited += 1
            yield current
            if depth < max_depth:
                for key, child in current.items():
                    if child_keys is not None and key not in child_keys:
                        continue
                    if isinstance(child, (dict, list, str)):
                        queue.append((child, depth + 1))
        elif isinstance(current, list) and depth < max_depth:
            for child in current:
                if isinstance(child, (dict, list, str)):
                    queue.append((child, depth + 1))


def _is_present(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, dict, tuple, set)):
        return bool(value)
    return True


def find_first(value: Any, keys: Iterable[str]) -> Any:
    """按层级和候选键顺序查找首个非空值，保留 0、False 等有效标量。"""
    key_tuple = tuple(keys)
    root = decode_structured(value)
    if isinstance(root, dict):
        for key in key_tuple:
            candidate = root.get(key)
            if _is_present(candidate):
                return decode_json_maybe(candidate)
    for mapping in iter_nested_dicts(root):
        for key in key_tuple:
            candidate = mapping.get(key)
            if _is_present(candidate):
                return decode_json_maybe(candidate)
    return None


def find_all_values(value: Any, keys: Iterable[str], *, max_items: int = 32) -> list[Any]:
    """收集候选键的不同非空值供冲突检查，达到上限立即停止。"""
    key_set = set(keys)
    results: list[Any] = []
    for mapping in iter_nested_dicts(value):
        for key, candidate in mapping.items():
            if key not in key_set or not _is_present(candidate):
                continue
            decoded = decode_json_maybe(candidate)
            if decoded not in results:
                results.append(decoded)
                if len(results) >= max_items:
                    return results
    return results


def unwrap_payload(value: Any) -> Any:
    """优先取 MCP 结构化结果，其次取业务包装；没有可用内层时保留外层。"""
    root = decode_structured(value)
    if isinstance(root, dict):
        for key in ("structured_content", "structuredContent", "data", "result"):
            candidate = root.get(key)
            if isinstance(candidate, (dict, list)) and candidate:
                return decode_structured(candidate)
    return root


def canonical_json(value: Any) -> str:
    """固定键顺序、分隔符和字符编码，用于可复算的合同摘要与证明链。"""
    return json.dumps(
        to_plain_data(value),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def sha256_hex(value: Any) -> str:
    """对原始字节、UTF-8 文本或规范化 JSON 生成十六进制摘要。"""
    if isinstance(value, bytes):
        data = value
    elif isinstance(value, str):
        data = value.encode("utf-8")
    else:
        data = canonical_json(value).encode("utf-8")
    return sha256(data).hexdigest()


__all__ = [
    "MCP_RESULT_KEYS",
    "canonical_json",
    "decode_json_maybe",
    "decode_structured",
    "find_all_values",
    "find_first",
    "is_mcp_error",
    "iter_nested_dicts",
    "public_payload",
    "sha256_hex",
    "to_plain_data",
    "unwrap_payload",
]
