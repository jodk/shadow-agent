"""本机管理鉴权。ASGI 服务须禁用代理头信任，保留真实对端与监听端口。"""

from hmac import compare_digest
from ipaddress import ip_address
from pathlib import Path
import re

from fastapi import Request

from ..config import AppConfig, read_admin_token
from .models import AdminError


_HOST = re.compile(r"(localhost|127\.0\.0\.1|\[::1\])(?::([1-9][0-9]{0,4}))?", re.ASCII | re.I)


def _forbidden() -> AdminError:
    return AdminError(403, "FORBIDDEN", "仅允许本机同源管理请求，请检查管理开关、来源与令牌文件")


def _check_source(request: Request) -> None:
    headers = request.headers
    peer, server = request.client, request.scope.get("server")
    try:
        if not peer or not ip_address(peer.host).is_loopback or not server:
            raise _forbidden()
    except ValueError:
        raise _forbidden() from None

    # 代理可能追加而非覆盖安全相关头，不取多值中的任意一个。
    if any(key.lower().startswith(("forwarded", "x-forwarded", "x-real-ip", "x-original-",
                                   "x-client-ip", "true-client-ip", "cf-connecting-ip", "via"))
           for key in headers):
        raise _forbidden()
    for key in ("host", "origin", "sec-fetch-site", "referer", "content-type"):
        if len(headers.getlist(key)) > 1:
            raise _forbidden()
    scheme = request.scope.get("scheme", "http")
    default_port = {"http": 80, "https": 443}.get(scheme)
    match = _HOST.fullmatch(headers.get("host", ""))
    if not match or not default_port:
        raise _forbidden()
    port = int(match[2] or default_port)
    if port > 65535 or port != (server[1] if server[1] is not None else default_port):
        raise _forbidden()
    authority = f"{scheme}://{match[1].lower()}"
    origins = {f"{authority}:{port}"}
    if port == default_port:
        origins.add(authority)
    site = headers.get("sec-fetch-site")
    if site is not None and site != "same-origin":
        raise _forbidden()
    origin = headers.get("origin")
    if origin is not None:
        if origin.lower() not in origins:
            raise _forbidden()
    elif (site is not None or "referer" in headers or "sec-fetch-mode" in headers
          or headers.get("user-agent", "").lower().startswith("mozilla/")):
        # 浏览器同源 GET 通常省略 Origin，须有浏览器保证的同源标记和同源来源页。
        referrer = headers.get("referer", "").lower()
        if request.method != "GET" or site != "same-origin" or not any(
            referrer.startswith(source + "/") for source in origins
        ):
            raise _forbidden()
    if request.method not in ("GET", "HEAD"):
        if headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
            raise _forbidden()


def authorize(request: Request, config: AppConfig, path: Path) -> None:
    """逐请求校验真实来源和独立 Bearer；只读取脚本创建的安全令牌。"""
    if not config.admin.enabled:
        raise _forbidden()
    _check_source(request)
    values = request.headers.getlist("authorization")
    scheme, _, supplied = (values[0] if len(values) == 1 else "").partition(" ")
    if scheme.lower() == "bearer" and supplied and supplied.isascii():
        try:
            expected = read_admin_token(config.admin.token_path(path))
        except (ValueError, OSError, RuntimeError):
            raise _forbidden() from None
        if compare_digest(supplied, expected):
            return
    raise AdminError(401, "UNAUTHORIZED", "请提供有效的本机管理令牌")
