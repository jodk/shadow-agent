"""捕获、封装和脱敏 Agent 侧的连接上下文。

调度器只复用提交时捕获的路由，不能从工具响应或连接器环境重建授权。
设置 ASYNC_TASK_CRED_ENC_KEY 后，请求头以认证信封保存；未配置时头值
仍为明文。该机制不封装 URL 或 stdio 的环境变量，原对象始终属于私有数据。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from .payload import canonical_json

CREDENTIAL_ENV_KEY = "ASYNC_TASK_CRED_ENC_KEY"
CONN_CTX_TTL_ENV_KEY = "ASYNC_TASK_CONN_CTX_TTL_SECONDS"
DEFAULT_CONN_CTX_TTL_SECONDS = 24 * 3600
REDACTED = "***"

_SEAL_ALG = "hmac-sha256-xor"


class ConnCtxSealError(ValueError):
    """凭据缺失、信封格式错误或认证失败，调用方不得带着未验证的数据继续。"""


def default_ttl_seconds() -> float:
    """解析默认授权有效期；未配置、格式错误或非正值使用内置时长。"""
    raw = os.getenv(CONN_CTX_TTL_ENV_KEY, "").strip()
    if not raw:
        return float(DEFAULT_CONN_CTX_TTL_SECONDS)
    try:
        value = float(raw)
    except ValueError:
        return float(DEFAULT_CONN_CTX_TTL_SECONDS)
    return value if value > 0 else float(DEFAULT_CONN_CTX_TTL_SECONDS)


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii")


def _b64decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text.encode("ascii"))


def _derive_keys(secret: str) -> tuple[bytes, bytes]:
    # 加密和认证分别使用不同标签派生的密钥，标签是已有存储格式的一部分。
    raw = secret.encode("utf-8")
    enc_key = hmac.new(raw, b"io.mcp.longtask.enc", hashlib.sha256).digest()
    mac_key = hmac.new(raw, b"io.mcp.longtask.mac", hashlib.sha256).digest()
    return enc_key, mac_key


def _xor_stream(data: bytes, key: bytes, nonce: bytes) -> bytes:
    output = bytearray()
    counter = 0
    while len(output) < len(data):
        block = hmac.new(key, nonce + counter.to_bytes(4, "big"), hashlib.sha256).digest()
        output.extend(block)
        counter += 1
    return bytes(a ^ b for a, b in zip(data, output))


def seal_headers(headers: dict[str, Any], secret: str) -> dict[str, Any]:
    """用独立随机数封装本次请求头，认证标签同时覆盖随机数和密文。"""
    if not secret:
        raise ConnCtxSealError("credential encryption key is empty")
    enc_key, mac_key = _derive_keys(secret)
    nonce = os.urandom(16)
    plaintext = canonical_json(headers).encode("utf-8")
    ciphertext = _xor_stream(plaintext, enc_key, nonce)
    tag = hmac.new(mac_key, nonce + ciphertext, hashlib.sha256).digest()
    return {
        "alg": _SEAL_ALG,
        "nonce": _b64encode(nonce),
        "data": _b64encode(ciphertext),
        "tag": _b64encode(tag),
    }


def unseal_headers(envelope: dict[str, Any], secret: str) -> dict[str, Any]:
    """先核对算法和认证标签再解封，仅接受 JSON 对象形式的请求头。"""
    if not isinstance(envelope, dict) or envelope.get("alg") != _SEAL_ALG:
        raise ConnCtxSealError("unsupported credential envelope")
    if not secret:
        raise ConnCtxSealError("credential encryption key is required to unseal headers")
    enc_key, mac_key = _derive_keys(secret)
    try:
        nonce = _b64decode(str(envelope.get("nonce") or ""))
        ciphertext = _b64decode(str(envelope.get("data") or ""))
        tag = _b64decode(str(envelope.get("tag") or ""))
    except Exception as exc:  # pragma: no cover - defensive
        raise ConnCtxSealError("malformed credential envelope") from exc
    expected = hmac.new(mac_key, nonce + ciphertext, hashlib.sha256).digest()
    if not hmac.compare_digest(expected, tag):
        raise ConnCtxSealError("credential envelope authentication failed")
    plaintext = _xor_stream(ciphertext, enc_key, nonce)
    try:
        decoded = json.loads(plaintext.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ConnCtxSealError("credential envelope payload is invalid") from exc
    if not isinstance(decoded, dict):
        raise ConnCtxSealError("credential envelope payload must be an object")
    return decoded


def encode_conn_ctx(conn_ctx: dict[str, Any] | None) -> dict[str, Any] | None:
    """为持久化创建副本；配置密钥时移除副本中的明文请求头，仅保留头名和信封。"""
    if not isinstance(conn_ctx, dict):
        return None
    stored = dict(conn_ctx)
    headers = stored.get("headers")
    if not isinstance(headers, dict) or not headers:
        stored.pop("headers", None)
        return stored
    stored["headerNames"] = sorted(str(key) for key in headers)
    secret = os.getenv(CREDENTIAL_ENV_KEY, "")
    if secret:
        stored["headersSealed"] = seal_headers(headers, secret)
        stored.pop("headers", None)
        stored["credentialsSealed"] = True
    else:
        stored["credentialsSealed"] = False
    return stored


def decode_conn_ctx(conn_ctx: dict[str, Any] | None) -> dict[str, Any] | None:
    """仅为本次实际调用解封头值，不修改任务存储中的信封。"""
    if not isinstance(conn_ctx, dict):
        return None
    working = dict(conn_ctx)
    envelope = working.pop("headersSealed", None)
    if isinstance(envelope, dict):
        working["headers"] = unseal_headers(envelope, os.getenv(CREDENTIAL_ENV_KEY, ""))
    return working


def redact_url(url: Any) -> str | None:
    """掩去身份、查询和片段，保留排查路由问题所需的主机与路径。"""
    if not isinstance(url, str) or not url.strip():
        return None
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return REDACTED
    netloc = parts.hostname or ""
    if parts.port:
        netloc = f"{netloc}:{parts.port}"
    if parts.username or parts.password:
        netloc = f"{REDACTED}@{netloc}"
    return urlunsplit((parts.scheme, netloc, parts.path, REDACTED if parts.query else "", ""))


def redact_conn_ctx(conn_ctx: dict[str, Any] | None) -> dict[str, Any]:
    """仅按白名单构造诊断摘要，不复制头值、密文、进程环境或命令行参数。"""
    if not isinstance(conn_ctx, dict):
        return {}
    headers = conn_ctx.get("headers")
    header_names = conn_ctx.get("headerNames")
    if not isinstance(header_names, list):
        header_names = sorted(str(key) for key in headers) if isinstance(headers, dict) else []
    safe: dict[str, Any] = {
        "server": conn_ctx.get("server"),
        "transport": conn_ctx.get("transport"),
        "url": redact_url(conn_ctx.get("url")),
        "headerNames": header_names,
        "envRef": list(conn_ctx.get("env_ref") or []),
        "calledTool": conn_ctx.get("called_tool"),
        "onBehalfOf": conn_ctx.get("on_behalf_of"),
        "scope": list(conn_ctx.get("scope") or []),
        "mode": conn_ctx.get("mode"),
        "capturedBy": conn_ctx.get("captured_by"),
        "acquiredAt": conn_ctx.get("acquired_at"),
        "expiresAt": conn_ctx.get("expires_at"),
        "credentialsSealed": bool(conn_ctx.get("credentialsSealed") or conn_ctx.get("headersSealed")),
    }
    return {key: value for key, value in safe.items() if value is not None}


def build_conn_ctx(
    registered: dict[str, Any] | None,
    *,
    called_tool: str,
    on_behalf_of: str | None = None,
    mode: str | None = None,
    now: float | None = None,
    ttl_seconds: float | None = None,
) -> dict[str, Any] | None:
    """从可信工具注册捕获地址、身份与到期时间；禁止传入工具自己的返回体。"""
    if not isinstance(registered, dict):
        return None
    import time

    now_ts = time.time() if now is None else float(now)
    ttl = default_ttl_seconds() if ttl_seconds is None else float(ttl_seconds)
    context: dict[str, Any] = {
        "server": str(registered.get("server") or ""),
        "transport": str(registered.get("transport") or "streamable_http"),
        "url": registered.get("url"),
        "headers": dict(registered.get("headers") or {}),
        "env_ref": list(registered.get("env_ref") or []),
        "called_tool": str(called_tool or registered.get("called_tool") or ""),
        "on_behalf_of": on_behalf_of or registered.get("on_behalf_of"),
        "scope": list(registered.get("scope") or []),
        "acquired_at": int(now_ts),
        "expires_at": int(now_ts + ttl),
        "mode": mode or registered.get("mode") or "carryover",
        "captured_by": "agent",
    }
    # 只有注册为本地子进程的连接才需要进程启动参数；这些字段不进入公开摘要。
    command = registered.get("command")
    if command:
        context["command"] = str(command)
        context["args"] = list(registered.get("args") or [])
        if registered.get("env"):
            context["env"] = dict(registered.get("env") or {})
    if not context.get("url"):
        context.pop("url", None)
    return encode_conn_ctx(context)


def conn_ctx_expired(conn_ctx: dict[str, Any] | None, *, now: float | None = None) -> bool:
    """检查是否已超过授权期限；兼容未保存过期时间的历史记录。"""
    if not isinstance(conn_ctx, dict):
        return False
    expires_at = conn_ctx.get("expires_at")
    if expires_at is None:
        return False
    try:
        expiry = float(expires_at)
    except (TypeError, ValueError):
        return False
    import time

    now_ts = time.time() if now is None else float(now)
    return now_ts > expiry


__all__ = [
    "CONN_CTX_TTL_ENV_KEY",
    "CREDENTIAL_ENV_KEY",
    "ConnCtxSealError",
    "build_conn_ctx",
    "conn_ctx_expired",
    "decode_conn_ctx",
    "default_ttl_seconds",
    "encode_conn_ctx",
    "redact_conn_ctx",
    "redact_url",
    "seal_headers",
    "unseal_headers",
]
