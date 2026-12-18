"""管理台 YAML 存储：原始字节版本、只读投影、离线合并和原子替换。"""
from __future__ import annotations

import hashlib
from importlib.machinery import PathFinder
import os
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile
from typing import Any
from urllib.parse import unquote, urlsplit

import yaml

from ..config import ENV_REFERENCE, AgentConfig, HarnessConfig, MCPServerConfig, ModelsConfig, SkillsConfig
from ..skills import _read_header, _skill_candidates
from .models import AdminError, EditConfig, PresetEdit, ServerEdit, invalid


_Row = dict[str, Any]
_ENV = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_HEADER = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_COMMAND = re.compile(r"[\w./:@+~-]+")
_SENSITIVE = re.compile(
    r"(?i)(?:^|[^a-z0-9])(?:api[-_]?key|access[-_]?key|(?:access[-_]?)?token|password|passwd|"
    r"secret|authorization|cookie|bearer|private[-_]?key)(?:$|[^a-z0-9])|\$\{|sk-[a-z0-9_-]{12,}"
)


def read_config(path: Path) -> tuple[bytes, str]:
    """版本包含注释、换行和编码等所有原始字节。"""
    try:
        raw = path.read_bytes()
    except OSError:
        raise AdminError(500, "COMMIT_FAILED", "无法读取启动配置，请检查文件权限") from None
    return raw, hashlib.sha256(raw).hexdigest()


def _load(raw: bytes) -> _Row:
    data = yaml.safe_load(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise invalid("配置必须是 YAML 对象")
    if "models" not in data:
        legacy = {**data["model"], "id": "default", "name": "默认模型"}
        data["models"] = {"active": "default", "presets": [legacy]}
    # 不保留第二份可能含旧明文密钥的 model。
    data.pop("model", None)
    return data


def _safe_url(value: str) -> bool:
    # 历史地址可能含用户信息、签名查询串或令牌。无法安全展示时整串隐藏。
    if not value or re.search(r"[\s\x00-\x1f\x7f\\?#]", value):
        return False
    try:
        url = urlsplit(value)
        return bool(
            url.scheme in {"http", "https"} and url.hostname and url.username is None
            and url.port != 0 and not url.netloc.endswith(":") and "%" not in url.netloc
            and not _SENSITIVE.search(unquote(url.path)) and "=" not in unquote(url.path)
        )
    except ValueError:
        return False


def _safe_command(value: str) -> bool:
    return bool(_COMMAND.fullmatch(value) and not _SENSITIVE.search(value) and "://" not in value)


def _public_server(row: _Row) -> _Row:
    server = MCPServerConfig.model_validate(row)
    url, command = server.url or "", server.command or ""
    return {
        "name": server.name, "enabled": server.enabled, "transport": server.transport,
        "url": url if _safe_url(url) else "", "command": command if _safe_command(command) else "",
        # 参数没有可靠的密钥边界，绝不把参数或掩码发给页面。
        "args": [], "argsConfigured": bool(server.args),
        "namespace_tools": server.namespace_tools, "lazy_tools": server.lazy_tools,
        "call_timeout_seconds": server.call_timeout_seconds,
        "headerKeys": sorted(server.headers), "envKeys": sorted(server.env),
    }


def _sections(harness: HarnessConfig) -> list[_Row]:
    rows = []
    for index, item in enumerate(harness.prompt_sections):
        name = item.get("name") or f"config-{index}"
        content = item.get("content", "")
        if not isinstance(name, str) or not isinstance(content, str):
            raise invalid("提示词分段名称和正文必须为文本")
        rows.append({"name": name, "content": content, "order": int(item.get("order", 0))})
    return rows


def public_config(raw: bytes) -> dict:
    """按字段白名单投影，不解析模型密钥，也不暴露 MCP 连接上下文。"""
    try:
        data = _load(raw)
        models = ModelsConfig.model_validate(data["models"])
        harness = HarnessConfig.model_validate(data.get("harness", {}))
        skills = SkillsConfig.model_validate(data.get("skills", {}))
        agent = AgentConfig.model_validate(data.get("agent", {}))
        return {
            "models": {"active": models.active, "presets": [
                {"id": p.id, "name": p.name or p.id, "model": p.model,
                 "base_url": p.base_url if _safe_url(p.base_url) else "",
                 "temperature": p.temperature, "timeout_seconds": p.timeout_seconds,
                 "keyConfigured": bool(p.api_key.strip()),
                 **({"keyReference": p.api_key} if ENV_REFERENCE.fullmatch(p.api_key) else {})}
                for p in models.presets
            ]},
            "agent": {"system_prompt": agent.system_prompt},
            "harness": {"prompt_sections": _sections(harness), "plugin_modules": harness.plugin_modules,
                        "enabled_plugins": harness.enabled_plugins, "disabled_modules": harness.disabled_modules},
            "skills": {"directories": skills.directories, "inline": [s.model_dump(include={
                "name", "description", "body", "keywords", "enabled", "user_invocable", "disable_model_invocation",
            }) for s in skills.inline]},
            "tools": {"mcp_servers": [_public_server(s) for s in data.get("tools", {}).get("mcp_servers", [])]},
        }
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError, RecursionError, yaml.YAMLError):
        raise invalid("请检查启动配置的 YAML 格式和必填字段") from None


def _credential(value: str, *, model: bool = False, required: bool = True) -> None:
    if not value.strip() or re.search(r"[\r\n\x00]", value) or re.fullmatch(r"[*•]+", value):
        raise invalid("凭据不能为空白、掩码或包含换行")
    if "${" not in value:
        return
    if (model and not ENV_REFERENCE.fullmatch(value)) or "${" in ENV_REFERENCE.sub("", value):
        raise invalid("凭据的环境变量引用格式无效，请使用 ${变量名}")
    if required:
        for name in ENV_REFERENCE.findall(value):
            resolved = os.getenv(name, "")
            if not resolved.strip() or re.search(r"[\x00\r\n]", resolved):
                raise invalid("凭据引用的环境变量未设置、为空或包含换行")


def _url(value: str, previous: str, label: str) -> str:
    if not value and previous and not _safe_url(previous):
        return previous
    if not _safe_url(value):
        raise invalid(f"{label}必须是无内嵌凭据、查询串或片段的 HTTP(S) 地址")
    return value


def _preset(edit: PresetEdit, old: _Row, active: bool) -> _Row:
    previous = old.get("base_url", "")
    url = _url(edit.base_url, previous, "模型地址")
    key = edit.api_key
    if key == "":
        if url != previous:
            raise invalid("新增模型或更换模型地址时须重新填写密钥")
        key = old.get("api_key")
    if not key:
        raise invalid("模型密钥为必填项，请填写新密钥或删除此预设")
    _credential(key, model=True, required=active or bool(edit.api_key))
    return {**old, **edit.model_dump(), "base_url": url, "api_key": key}


def _merge_map(previous: dict[str, str], incoming: dict[str, str | None] | None,
               *, changed: bool, headers: bool, enabled: bool) -> dict[str, str]:
    if incoming is None:
        return {}
    result = dict(previous)
    if changed and any(incoming.get(key, "") == "" for key in previous):
        raise invalid("MCP 目标已变化，请逐项重填或清除原请求头和环境变量")
    for key, value in incoming.items():
        if not (_HEADER if headers else _ENV).fullmatch(key):
            raise invalid("MCP 请求头或环境变量名称不合法")
        if value is None:
            result.pop(key, None)
        elif value != "":
            result[key] = value
    if headers and len({k.lower() for k in result}) != len(result):
        raise invalid("MCP 请求头名称不能重复")
    for key, value in result.items():
        _credential(value, required=enabled or bool(incoming.get(key)))
    return result


def _server(edit: ServerEdit, old: _Row) -> _Row:
    transport = edit.transport.strip().lower()
    if transport not in {"stdio", "sse", "http", "streamable_http", "streamablehttp"}:
        raise invalid("MCP 传输方式不受支持")
    previous = MCPServerConfig.model_validate(old or {"name": edit.name})
    old_url, old_command = previous.url or "", previous.command or ""
    url, command = edit.url, edit.command
    if url or transport != "stdio":
        url = _url(url, old_url, "MCP 地址")
    if not command and old_command and not _safe_command(old_command):
        command = old_command
    elif (command or transport == "stdio") and not _safe_command(command):
        raise invalid("stdio 命令须为单独的可执行程序，参数请分行填写")
    if any(not arg or re.search(r"[\x00\r\n]", arg) or _SENSITIVE.search(arg)
           or ("://" in arg and not _safe_url(arg)) for arg in edit.args):
        raise invalid("stdio 参数不能夹带密钥、引用或换行，请使用环境变量")
    args = edit.args or previous.args
    changed = (url, command, transport, args) != (
        old_url, old_command, previous.transport.strip().lower(), previous.args,
    )
    if changed and previous.args and not edit.args:
        raise invalid("更换 MCP 目标时须重新填写隐藏参数，或删除后以新名称添加")
    result = {**old, **edit.model_dump(), "args": args, "url": url or None,
              "command": command or None, "transport": transport}
    if changed:
        # 目标发生改变时，旧身份、授权范围和连接上下文一并失效。
        for key in ("on_behalf_of", "scope", "auth_mode", "conn_ctx_ttl_seconds", "conn_ctx", "connCtx"):
            result.pop(key, None)
    result["headers"] = _merge_map(previous.headers, edit.headers, changed=changed,
                                    headers=True, enabled=edit.enabled)
    result["env"] = _merge_map(previous.env, edit.env, changed=changed,
                                headers=False, enabled=edit.enabled)
    return result


def _inside(base: Path, path: Path) -> Path:
    if ".." in path.parts or not path.resolve(strict=True).is_relative_to(base):
        raise invalid("插件或 Skill 路径不能穿越目录或通过链接离开项目")
    return path


def _check_module(base: Path, name: str) -> None:
    if name.endswith(".py"):
        if not _inside(base, base / name).is_file():
            raise invalid("插件须指向项目内的 Python 文件")
        return
    # util.find_spec('a.b') 会先执行 a/__init__.py。逐级定位，不提前导入候选代码。
    search = None
    parts = name.split(".")
    for index, part in enumerate(parts):
        if not part.isidentifier():
            raise invalid("插件模块名称无效")
        fullname = ".".join(parts[:index + 1])
        cached = sys.modules.get(fullname)
        spec = cached.__spec__ if cached else PathFinder.find_spec(fullname, search)
        if not spec or spec.origin in {"built-in", "frozen"}:
            raise invalid("插件模块必须来自可导入的项目内代码")
        if spec.origin:
            _inside(base, Path(spec.origin))
        search = spec.submodule_search_locations
        for location in search or []:
            _inside(base, Path(location))
        if (index < len(parts) - 1 and not search) or (index == len(parts) - 1 and not spec.origin):
            raise invalid("插件模块不存在或来源无法核实")


def _check_skill(base: Path, name: str) -> None:
    root = _inside(base, base / name)
    if not (root.is_dir() or root.is_file() and root.suffix.lower() == ".md"):
        raise invalid("Skill 路径必须指向项目内目录或 Markdown 文件")
    # 与运行时使用同一候选枚举和头部解析器，防止包内文件或 python_module 链接逃逸。
    for folder, markdown, manifest in _skill_candidates(root):
        meta = {}
        if manifest:
            meta = yaml.safe_load(_inside(base, manifest).read_text(encoding="utf-8")) or {}
        with _inside(base, markdown).open(encoding="utf-8-sig") as stream:
            meta = {**meta, **_read_header(stream)}
        if meta.get("python_module"):
            module = _inside(base, folder / meta["python_module"])
            if not module.is_file() or module.suffix != ".py":
                raise invalid("Skill 模块必须是项目内 Python 文件")


def _unique(values: list[str], label: str) -> None:
    if len(set(values)) != len(values):
        raise invalid(f"{label}不能重复")


def _validate(view: EditConfig, data: _Row, base: Path) -> None:
    ids = [p.id for p in view.models.presets]
    _unique(ids, "模型预设 ID")
    if view.models.active not in ids:
        raise invalid("当前模型必须对应一个已有预设")
    h = view.harness
    _unique([s.name for s in h.prompt_sections], "提示词分段名称")
    _unique(h.plugin_modules, "插件模块")
    _unique(h.enabled_plugins, "启用插件名称")
    _unique(h.disabled_modules, "停用模块")
    _unique(view.skills.directories, "Skill 路径")
    _unique([s.name for s in view.skills.inline], "文本 Skill 名称")
    _unique([s.name for s in view.tools.mcp_servers], "MCP 服务名称")
    if not set(h.disabled_modules).issubset(h.plugin_modules):
        raise invalid("停用模块必须来自插件模块列表")
    # 兼容启动配置中已有的外部只读引用；新增或重新启用必须核验真实来源。
    old = data.get("harness", {})
    for name in h.plugin_modules:
        if name not in old.get("plugin_modules", []) or (
            name in old.get("disabled_modules", []) and name not in h.disabled_modules
        ):
            _check_module(base, name)
    for name in view.skills.directories:
        if name not in data.get("skills", {}).get("directories", []):
            _check_skill(base, name)


def prepare_config(path: Path, raw: bytes, changes: dict) -> bytes:
    """只在内存合并完整编辑视图；保留不可编辑段、关联高级字段及未展开引用。"""
    view = EditConfig.parse(changes)
    try:
        data = _load(raw)
        _validate(view, data, path.resolve().parent)
        old_models = data["models"]
        presets = {p["id"]: p for p in old_models["presets"]}
        data["models"] = {**old_models, "active": view.models.active, "presets": [
            _preset(p, presets.get(p.id, {}), p.id == view.models.active) for p in view.models.presets
        ]}
        data["agent"] = {**data.get("agent", {}), **view.agent.model_dump()}
        harness = data.get("harness", {})
        sections = {s.get("name") or f"config-{i}": s for i, s in enumerate(harness.get("prompt_sections", []))}
        data["harness"] = {**harness, **view.harness.model_dump(), "prompt_sections": [
            {**sections.get(s.name, {}), **s.model_dump()} for s in view.harness.prompt_sections
        ]}
        data["skills"] = {**data.get("skills", {}), **view.skills.model_dump()}
        tools = data.get("tools", {})
        servers = {s["name"]: s for s in tools.get("mcp_servers", [])}
        data["tools"] = {**tools, "mcp_servers": [
            _server(s, servers.get(s.name, {})) for s in view.tools.mcp_servers
        ]}
        return yaml.safe_dump(data, allow_unicode=True, sort_keys=False).encode("utf-8")
    except (OSError, ImportError, RuntimeError):
        raise invalid("请检查插件和 Skill 的项目路径、文件权限及模块来源") from None
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError, yaml.YAMLError):
        raise invalid("请检查配置格式、扩展文件和必填字段") from None


def _atomic_write(path: Path, content: bytes, *, expected: bytes | None = None) -> None:
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False) as f:
            temporary = Path(f.name)
            os.fchmod(f.fileno(), 0o600)
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        if expected is not None:
            _check_revision(path, expected)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _check_revision(path: Path, expected: bytes) -> None:
    if path.is_symlink() or not path.is_file() or path.read_bytes() != expected:
        raise AdminError(409, "REVISION_CONFLICT", "磁盘配置已变化，请核对版本后重试")


def commit_config(path: Path, raw: bytes, candidate: bytes) -> None:
    """先校验并保存上版，再在最终替换前复核磁盘，避免覆盖外部编辑。"""
    try:
        _check_revision(path, raw)
        _atomic_write(path.with_name(path.name + ".bak"), raw)
        _atomic_write(path, candidate, expected=raw)
    except OSError:
        raise AdminError(500, "COMMIT_FAILED", "配置保存失败，请检查文件权限和磁盘空间") from None


def restore_config(path: Path, raw: bytes) -> None:
    """运行时切换失败后原子恢复原始字节，不覆盖备份。"""
    try:
        _atomic_write(path, raw)
    except OSError:
        raise AdminError(500, "COMMIT_FAILED", "配置回滚失败，请停服核对备份") from None
