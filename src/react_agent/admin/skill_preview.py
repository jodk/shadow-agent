"""只读技能预览：仅处理内存中的文本，不接触目录加载器和运行配置。"""

import asyncio
import base64
import binascii
import json
import stat
import unicodedata
from io import BytesIO, StringIO
from typing import TypedDict
from zipfile import BadZipFile, ZipFile

import yaml
from fastapi import Request
from starlette.requests import ClientDisconnect
from yaml import events
from yaml.nodes import MappingNode, ScalarNode

from .models import AdminError


MAX_FILE_BYTES = 256 * 1024
MAX_REQUEST_BYTES = 2 * 1024 * 1024
# base64 会增加请求体积，因此压缩包本体限制在 1.5 MiB 以内，
# 让包编码后的 JSON 仍然落在 MAX_REQUEST_BYTES 之内。
MAX_ARCHIVE_BYTES = 1_500_000
MAX_ARCHIVE_UNCOMPRESSED_BYTES = 2 * MAX_FILE_BYTES
MAX_ARCHIVE_ENTRIES = 256
_SWITCHES = {
    "true": True, "yes": True, "on": True, "1": True,
    "false": False, "no": False, "off": False, "0": False,
}


class SkillDraft(TypedDict):
    """与管理台手工新增的纯文本技能共用编辑字段。"""

    name: str
    description: str
    body: str
    keywords: list[str]
    enabled: bool
    user_invocable: bool
    disable_model_invocation: bool


def _invalid_request() -> AdminError:
    return AdminError(
        422,
        "INVALID_REQUEST",
        "请提交仅含文件名和 UTF-8 文本，或文件名和 ZIP base64 内容的 JSON",
    )


def _invalid_skill(message: str) -> AdminError:
    return AdminError(422, "INVALID_SKILL", message)


def _check_request_size(size: int) -> None:
    if size > MAX_REQUEST_BYTES:
        raise AdminError(413, "SKILL_TOO_LARGE", "预览请求不能超过 2 MiB")


def _envelope(pairs: list[tuple[str, object]]) -> dict[str, str]:
    # 在转为字典前检查数量，避免重复键被覆盖。
    if len(pairs) != 2:
        raise _invalid_request()
    fields = {k: v for k, v in pairs if isinstance(k, str) and isinstance(v, str)}
    if set(fields) != {"filename", "content"} and set(fields) != {"filename", "content_base64"}:
        raise _invalid_request()
    return fields


async def read_preview(request: Request) -> SkillDraft:
    """限制实际流量；只在完整信封通过检查后解析文件。"""
    raw = bytearray()
    try:
        declared = request.headers.get("content-length", "0")
        if not declared.isascii() or not declared.isdecimal():
            raise _invalid_request()
        _check_request_size(int(declared))
        async for chunk in request.stream():
            _check_request_size(len(raw) + len(chunk))
            raw.extend(chunk)
        # 数字不属于信封，避免将超长数字转换为大整数。
        fields = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_envelope,
            parse_int=lambda _: None,
        )
        if not isinstance(fields, dict):
            raise _invalid_request()
    except (ValueError, RecursionError, ClientDisconnect):
        raise _invalid_request() from None
    if "content_base64" in fields:
        try:
            encoded = fields["content_base64"].encode("ascii")
            archive = base64.b64decode(encoded, validate=True)
        except (UnicodeEncodeError, binascii.Error, ValueError):
            raise _invalid_request() from None
        if len(archive) > MAX_ARCHIVE_BYTES:
            raise AdminError(413, "SKILL_TOO_LARGE", "技能 ZIP 包不能超过 1.5 MiB")
        return await asyncio.to_thread(parse_skill_archive, fields["filename"], archive)
    return await asyncio.to_thread(parse_skill, fields["filename"], fields["content"])


class _HeaderLoader(yaml.SafeLoader):
    """所有层级只允许唯一字符串键，不调用 SafeLoader 的合并逻辑。"""

    def construct_mapping(self, node: MappingNode, deep: bool = False) -> dict[str, object]:
        mapping: dict[str, object] = {}
        for key_node, value_node in node.value:
            if key_node.tag != self.DEFAULT_SCALAR_TAG:
                raise yaml.YAMLError()
            key = self.construct_scalar(key_node)
            if key == "<<" or key in mapping:
                raise yaml.YAMLError()
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


def _binary_digit(_loader: _HeaderLoader, node: ScalarNode) -> bool | None:
    # 不构造任意精度整数，也不把 01、+1、0x1 等隐式进制写法当作权限。
    return _SWITCHES.get(node.value)


_HeaderLoader.add_constructor("tag:yaml.org,2002:int", _binary_digit)


def _header(text: str) -> dict[str, object]:
    """先检查事件再构造对象；空头和仅有注释的头没有文档事件。"""
    depth = documents = 0
    try:
        for count, event in enumerate(yaml.parse(text, Loader=yaml.SafeLoader), 1):
            # AliasEvent 和锚点定义都有 anchor。
            if (count > 4096 or getattr(event, "anchor", None) is not None
                    or getattr(event, "tag", None) is not None):
                raise yaml.YAMLError()
            if isinstance(event, events.DocumentStartEvent):
                documents += 1
                if documents > 1 or event.tags:
                    raise yaml.YAMLError()
            elif isinstance(event, events.CollectionStartEvent):
                depth += 1
                if depth > 8:
                    raise yaml.YAMLError()
            elif isinstance(event, events.CollectionEndEvent):
                depth -= 1
            elif isinstance(event, events.ScalarEvent):
                # YAML 转义也可能产生源文件里没有的 NUL 或孤立代理码。
                if "\0" in event.value:
                    raise yaml.YAMLError()
                event.value.encode("utf-8")
        data = yaml.load(text, Loader=_HeaderLoader) if documents else {}
        if not isinstance(data, dict):
            raise yaml.YAMLError()
        return data
    except (yaml.YAMLError, ValueError, OverflowError, RecursionError):
        raise _invalid_skill("请检查技能 YAML 头的格式、键名或复杂度") from None


def _split(text: str) -> tuple[dict[str, object], str]:
    stream = StringIO(text)
    if stream.readline().rstrip() != "---":
        return {}, text
    start = stream.tell()
    while line := stream.readline():
        if line.rstrip() == "---":
            return _header(text[start:stream.tell() - len(line)]), stream.read()
    raise _invalid_skill("技能 YAML 头缺少结束行 ---")


def _flag(header: dict[str, object], key: str, default: bool) -> bool:
    flags: set[bool] = set()
    for spelling in {key, key.replace("_", "-")}:
        if spelling not in header:
            continue
        value = header[spelling]
        if isinstance(value, str):
            value = _SWITCHES.get(value.strip().lower())
        if not isinstance(value, bool):
            raise _invalid_skill("技能开关必须是明确的布尔值")
        flags.add(value)
    if len(flags) > 1:
        raise _invalid_skill("同一技能开关的两种写法取值冲突")
    return next(iter(flags), default)


def parse_skill(filename: str, content: str) -> SkillDraft:
    """校验完整文件字节数，保留正文原文，仅提取白名单字段。"""
    try:
        name_size = len(filename.encode("utf-8"))
        size = len(content.encode("utf-8"))
    except UnicodeError:
        raise _invalid_request() from None
    if size > MAX_FILE_BYTES:
        raise AdminError(413, "SKILL_TOO_LARGE", "技能文件不能超过 256 KiB")
    stem = filename[:-3].strip()
    if (name_size > 255 or not stem or not filename.lower().endswith(".md")
            or any(c in "/\\" or unicodedata.category(c) == "Cc" for c in filename)):
        raise _invalid_skill("请上传文件名有效且不含路径的 .md 文件")
    if "\0" in content:
        raise _invalid_skill("技能文本不能含 NUL 字符")
    header, body = _split(content.removeprefix("\ufeff"))
    if not body.strip():
        raise _invalid_skill("技能正文不能为空")

    def field(key: str) -> str:
        value = header.get(key, "")
        if not isinstance(value, str):
            raise _invalid_skill("技能名称和描述必须是字符串")
        return value.strip()

    name = field("name") or ("" if stem.lower() == "skill" else stem)
    description, camel, snake = map(field, ("description", "whenToUse", "when_to_use"))
    keywords: list[str] = []
    for key in ("triggers", "keywords"):
        if key in header:
            items = header[key]
            if not isinstance(items, list) or not all(isinstance(s, str) and s.strip() for s in items):
                raise _invalid_skill("技能关键词必须是非空字符串组成的数组")
            keywords = [s.strip() for s in items]
    return SkillDraft(
        name=name, description=description or camel or snake, body=body, keywords=keywords,
        enabled=_flag(header, "enabled", True),
        user_invocable=_flag(header, "user_invocable", True),
        disable_model_invocation=_flag(header, "disable_model_invocation", False),
    )


def parse_skill_archive(filename: str, archive: bytes) -> SkillDraft:
    """从 ZIP 包中读取唯一的 Markdown 技能文件并复用文本校验。

    管理台最终保存的是 inline Skill，因此 ZIP 中的辅助文件只用于包完整性
    检查，不会写入配置。包内必须包含恰好一个 ``.md`` 文件。
    """

    try:
        name_size = len(filename.encode("utf-8"))
    except UnicodeError:
        raise _invalid_request() from None
    if (
        name_size > 255
        or not filename
        or not filename.lower().endswith(".zip")
        or any(c in "/\\" or unicodedata.category(c) == "Cc" for c in filename)
    ):
        raise _invalid_skill("请上传文件名有效且不含路径的 .zip 文件")
    if len(archive) > MAX_ARCHIVE_BYTES:
        raise AdminError(413, "SKILL_TOO_LARGE", "技能 ZIP 包不能超过 1.5 MiB")

    candidates: list[tuple[str, object]] = []
    seen: set[str] = set()
    uncompressed = 0
    try:
        with ZipFile(BytesIO(archive)) as package:
            for info in package.infolist():
                if len(seen) >= MAX_ARCHIVE_ENTRIES:
                    raise _invalid_skill("技能 ZIP 包含的文件数量过多")
                raw_name = info.filename
                if not isinstance(raw_name, str) or "\0" in raw_name or "\\" in raw_name:
                    raise _invalid_skill("技能 ZIP 包含无效路径")
                checked_name = raw_name[:-1] if info.is_dir() and raw_name.endswith("/") else raw_name
                parts = checked_name.split("/")
                if (
                    not checked_name
                    or checked_name.startswith("/")
                    or any(part in {"", ".", ".."} for part in parts)
                ):
                    raise _invalid_skill("技能 ZIP 包含不安全路径")
                if raw_name in seen:
                    raise _invalid_skill("技能 ZIP 包含重复文件")
                seen.add(raw_name)
                mode = (info.external_attr >> 16) & 0o170000
                if mode == stat.S_IFLNK:
                    raise _invalid_skill("技能 ZIP 不允许包含符号链接")
                if info.flag_bits & 0x1:
                    raise _invalid_skill("技能 ZIP 不支持加密文件")
                if info.is_dir():
                    continue
                uncompressed += info.file_size
                if (
                    info.file_size > MAX_FILE_BYTES
                    or uncompressed > MAX_ARCHIVE_UNCOMPRESSED_BYTES
                ):
                    raise AdminError(
                        413,
                        "SKILL_TOO_LARGE",
                        "技能 ZIP 解压后的文件不能超过 512 KiB",
                    )
                if raw_name.lower().endswith(".md"):
                    candidates.append((raw_name, info))
            if len(candidates) != 1:
                raise _invalid_skill("技能 ZIP 必须包含恰好一个 .md 技能文件")
            inner_name, info = candidates[0]
            try:
                content = package.read(info)
            except (BadZipFile, RuntimeError, OSError):
                raise _invalid_skill("技能 ZIP 中的文件无法读取") from None
    except BadZipFile:
        raise _invalid_skill("技能 ZIP 文件格式无效") from None

    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        raise _invalid_skill("技能 ZIP 中的 .md 文件必须是 UTF-8 文本") from None
    return parse_skill(inner_name.rsplit("/", 1)[-1], text)
