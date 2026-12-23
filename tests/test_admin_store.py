"""只在临时目录验证 YAML 管理契约和本机访问边界。"""

import hashlib
import json
import os
from pathlib import Path
import stat
from typing import Any

from fastapi import Request
import pytest
import yaml

from react_agent.admin.models import AdminError
from react_agent.admin.security import authorize
from react_agent.admin.store import (
    commit_config, prepare_config, public_config, read_config, restore_config,
)
from react_agent.config import load_config


@pytest.fixture
def path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("T02_TEST_KEY", "private-expanded")
    file = tmp_path / "agent.yml"
    file.write_text("""# 此行也参与版本计算
models: {active: default, presets: [{id: default, name: 默认模型, model: demo, api_key: '${T02_TEST_KEY}', base_url: 'https://model.test/v1'}]}
agent: {max_steps: 7}
harness:
  prompt_sections: [{name: rules, content: '保持简洁', order: 1, requires_tools: true}]
tools:
  rest: {files: [other.yaml]}
  mcp_servers:
    - name: remote
      transport: sse
      url: https://old.test/mcp
      headers: {Authorization: 'Bearer ${T02_TEST_KEY}', X-Old: private-header}
      on_behalf_of: private-user
      scope: [private-scope]
      reconnect_attempts: 5
    - name: local
      command: demo
      args: ['--token', private-arg]
      env: {APP_KEY: private-env}
logging: {file: private-log}
""", encoding="utf-8")
    return file


def test_legacy_roundtrip_projection_and_merge(path: Path) -> None:
    raw, revision = read_config(path)
    assert revision == hashlib.sha256(path.read_bytes()).hexdigest()
    view = public_config(raw)
    assert set(view) == {"models", "agent", "tools", "skills", "harness"}
    assert "private-" not in json.dumps(view)
    assert view["models"]["active"] == "default"
    preset = view["models"]["presets"][0]
    assert preset["keyConfigured"] is True
    assert preset["keyReference"] == "${T02_TEST_KEY}" and "api_key" not in preset
    assert json.dumps(view).count("T02_TEST_KEY") == 1  # MCP 请求头不得回显同名引用
    preset.update(api_key="", keyConfigured=False)
    view["agent"]["system_prompt"] = "回答要简洁。"
    view["harness"]["prompt_sections"][0]["order"] = 5
    view["skills"]["inline"] = [dict(name="brief", description="摘要", body="正文",
                                     keywords=["摘要"], enabled=True, user_invocable=True,
                                     disable_model_invocation=False)]
    remote, local = view["tools"]["mcp_servers"]
    assert local["args"] == [] and local["argsConfigured"] is True
    remote["headers"] = {"X-Old": None, "Authorization": "", "New": "private-new"}
    local["env"] = {}
    view["tools"]["mcp_servers"].reverse()
    candidate = prepare_config(path, raw, view)
    assert path.read_bytes() == raw
    data = yaml.safe_load(candidate)
    assert "model" not in data
    assert data["models"]["presets"][0]["api_key"] == "${T02_TEST_KEY}"
    assert data["agent"] == {"max_steps": 7, "system_prompt": "回答要简洁。"}
    assert data["harness"]["prompt_sections"][0]["requires_tools"] is True
    assert data["tools"]["rest"]["files"] == ["other.yaml"]
    assert data["logging"] == {"file": "private-log"}
    local, remote = data["tools"]["mcp_servers"]
    assert remote["headers"] == {"New": "private-new", "Authorization": "Bearer ${T02_TEST_KEY}"}
    assert remote["on_behalf_of"] == "private-user" and remote["reconnect_attempts"] == 5
    assert local["args"][-1] == "private-arg" and local["env"]["APP_KEY"] == "private-env"
    readonly = (b"keyConfigured", b"keyReference", b"headerKeys", b"envKeys", b"argsConfigured")
    assert not any(k in candidate for k in readonly)
    assert "private-" not in json.dumps(public_config(candidate))


@pytest.mark.parametrize("key", [
    "private-key", "${9KEY}", "${BAD-KEY}", "prefix${KEY}", "${KEY}suffix",
    "${KEY}${OTHER}", " ${KEY}", "${KEY} ", "${KEY}\n",
])
def test_non_reference_model_keys_remain_write_only(path: Path, key: str) -> None:
    data = yaml.safe_load(path.read_bytes())
    data["models"]["presets"][0]["api_key"] = key
    view = public_config(yaml.safe_dump(data).encode())
    preset = view["models"]["presets"][0]
    assert preset["keyConfigured"] is True
    assert "keyReference" not in preset and "api_key" not in preset
    assert "private-" not in json.dumps(view) and "${" not in json.dumps(view)


def test_new_targets_and_switch_by_id(path: Path) -> None:
    raw = path.read_bytes()
    view = public_config(raw)
    models = view["models"]
    models["active"] = "other"
    models["presets"].insert(0, dict(models["presets"][0], id="other", name="备用",
                                     api_key="private-key", base_url="http://localhost:8801/v1"))
    servers = view["tools"]["mcp_servers"]
    servers[0].update(url="https://new.test/mcp", headers=None)
    servers[1].update(command="another", args=["-m", "package"], env={"APP_KEY": "${T02_TEST_KEY}"})
    servers.append(dict(servers[0], name="new", transport="streamablehttp",
                        headers={"Authorization": "Bearer ${T02_TEST_KEY}"}))
    candidate = prepare_config(path, raw, view)
    data = yaml.safe_load(candidate)
    assert data["models"]["presets"][1]["api_key"] == "${T02_TEST_KEY}"
    remote, local, new = data["tools"]["mcp_servers"]
    assert not remote.get("headers") and not remote.get("scope") and not remote.get("on_behalf_of")
    assert remote["reconnect_attempts"] == 5
    assert local["env"] == {"APP_KEY": "${T02_TEST_KEY}"}
    assert new["headers"] == {"Authorization": "Bearer ${T02_TEST_KEY}"}
    saved = public_config(candidate)
    plain, reference = saved["models"]["presets"]
    assert "keyReference" not in plain and reference["keyReference"] == "${T02_TEST_KEY}"
    assert "private-" not in json.dumps(saved) and "T02_TEST_KEY" not in json.dumps(saved["tools"])
    commit_config(path, raw, candidate)
    assert load_config(path).model.api_key == "private-key"


@pytest.mark.parametrize("field,value", [
    ("models.presets.0.base_url", "https://other.test"),
    ("models.presets.0.api_key", None), ("models.presets.0.api_key", "${T02_INVALID-KEY}"),
    ("models.presets.0.temperature", float("nan")), ("models.presets.0.timeout_seconds", 0),
    ("models.active", "absent"), ("tools.mcp_servers.0.url", "https://new.test"),
    ("tools.mcp_servers.0.transport", "http"), ("tools.mcp_servers.1.command", "other"),
    ("tools.mcp_servers.1.args", ["new"]), ("tools.mcp_servers.0.call_timeout_seconds", float("inf")),
    ("tools.mcp_servers.0.headers", {"New": "private-test\nheader"}),
    ("tools.mcp_servers.0.env", {"BAD=NAME": "private-value"}),
    ("tools.mcp_servers.0.name", "local"), ("tools.mcp_servers.0.scope", ["invalid"]),
    ("harness.prompt_sections.0.python_module", "private-path"), ("agent.max_steps", 100),
    ("agent.system_prompt", "  "), ("harness.disabled_modules", ["absent"]),
    ("harness.plugin_modules", ["os"]), ("skills.directories", ["../"]),
    ("admin", {"enabled": False}), ("models.presets.0.name", {"a": "private-test"}),
])
def test_invalid_edits_are_safe(path: Path, field: str, value: Any) -> None:
    raw = path.read_bytes()
    view = public_config(raw)
    parts = field.split(".")
    item = view
    for part in parts[:-1]:
        item = item[int(part) if part.isdigit() else part]
    item[parts[-1]] = value
    with pytest.raises(AdminError) as error:
        prepare_config(path, raw, view)
    assert error.value.status == 422 and error.value.code == "INVALID_CONFIG"
    assert "private-" not in str(error.value) and path.read_bytes() == raw


def test_no_partial_config_or_duplicate_name(path: Path) -> None:
    raw = path.read_bytes()
    view = public_config(raw)
    with pytest.raises(AdminError):
        prepare_config(path, raw, {"agent": view["agent"]})
    view["models"]["presets"] *= 2
    with pytest.raises(AdminError):
        prepare_config(path, raw, view)


def test_hidden_target_and_explicit_replacement(path: Path) -> None:
    raw = path.read_bytes().replace(b"https://old.test/mcp", b"https://user:private-url@old.test/mcp?key=private-query")
    view = public_config(raw)
    remote, local = view["tools"]["mcp_servers"]
    assert not remote["url"] and "private-" not in json.dumps(view)
    assert b"private-query" in prepare_config(path, raw, view)
    remote.update(headers=None, url="https://new.test/?token=private-url")
    with pytest.raises(AdminError):
        prepare_config(path, raw, view)
    remote.update(url="https://new.test", headers={"Authorization": "private-new"})
    with pytest.raises(AdminError):  # 仍有旧 X-Old 待清除
        prepare_config(path, raw, view)
    remote.update(headers=None)
    local.update(command="other", env=None)
    with pytest.raises(AdminError):  # 隐藏参数也不能转发给新命令
        prepare_config(path, raw, view)
    local.update(args=["--api-key=private-arg"])
    with pytest.raises(AdminError):
        prepare_config(path, raw, view)


def test_project_sources_without_import(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = path.parent
    project = base / "project"
    project.mkdir()
    config = project / "config.yml"
    monkeypatch.syspath_prepend(str(project))
    (project / "demo.py").write_text("raise RuntimeError('不能导入')")
    package = project / "t02package"
    package.mkdir()
    (package / "__init__.py").write_text("raise RuntimeError('不能导入')")
    (package / "demo.py").write_text("")
    skill = project / "skills"
    skill.mkdir()
    (skill / "guide.md").write_text("# 文本")
    raw = path.read_bytes()
    view = public_config(raw)
    view["harness"].update(plugin_modules=["./demo.py", "t02package.demo"], disabled_modules=["./demo.py"])
    view["skills"]["directories"] = ["skills"]
    prepare_config(config, raw, view)
    (base / "outside.py").write_text("")
    (project / "link.py").symlink_to(base / "outside.py")
    for bad in ["../outside.py", "link.py", "not_a_module"]:
        view["harness"]["plugin_modules"] = ["./demo.py", bad]
        with pytest.raises(AdminError):
            prepare_config(config, raw, view)
    view["harness"]["plugin_modules"] = ["./demo.py"]
    (skill / "guide.md").write_text("---\npython_module: ../../outside.py\n---\n")
    with pytest.raises(AdminError):
        prepare_config(config, raw, view)


def test_atomic_commit_conflict_and_rollback(path: Path) -> None:
    raw = path.read_bytes()
    backup = path.with_name(path.name + ".bak")
    candidate = raw + b"\n"
    commit_config(path, raw, candidate)
    assert backup.read_bytes() == raw and path.read_bytes() == candidate
    assert all(stat.S_IMODE(f.stat().st_mode) == 0o600 for f in (backup, path))
    with pytest.raises(AdminError) as error:
        commit_config(path, raw, b"stale")
    assert error.value.status == 409 and error.value.code == "REVISION_CONFLICT"
    assert path.read_bytes() == candidate and backup.read_bytes() == raw
    restore_config(path, raw)
    assert path.read_bytes() == raw


@pytest.mark.parametrize("failure", ["backup", "config"])
def test_replace_failure_keeps_original(path: Path, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    raw = path.read_bytes()
    replace = os.replace

    def fail(source: Path, dest: Path) -> None:
        if (Path(dest) == path) == (failure == "config"):
            raise OSError("private-path")
        replace(source, dest)

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(AdminError) as error:
        commit_config(path, raw, b"candidate")
    assert error.value.code == "COMMIT_FAILED" and "private-" not in str(error.value)
    assert path.read_bytes() == raw
    assert {f.name for f in path.parent.iterdir()} <= {path.name, path.name + ".bak"}


_TOKEN = "test-only-" * 5


def _request(client: str = "127.0.0.1", method: str = "GET", **headers: str) -> Request:
    values = {"authorization": f"Bearer {_TOKEN}", "host": "localhost:8000", **headers}
    return Request({"type": "http", "scheme": "http", "method": method, "path": "/api/admin/config",
                    "client": (client, 5000), "server": ("127.0.0.1", 8000),
                    "headers": [(k.encode(), v.encode()) for k, v in values.items()]})


def test_local_auth_and_token_rotation(path: Path) -> None:
    config = load_config(path)
    token = path.parent / "data" / "admin-token"
    with pytest.raises(AdminError):
        authorize(_request(), config, path)
    assert not token.exists()
    token.parent.mkdir()
    token.write_text(_TOKEN + "\n")
    token.chmod(0o600)
    authorize(_request(), config, path)
    authorize(_request("::1", host="[::1]:8000", origin="http://[::1]:8000"), config, path)
    authorize(_request(method="PATCH", origin="http://localhost:8000",
                       **{"content-type": "application/json; charset=utf-8"}), config, path)
    for bearer in ("", "Bearer wrong", "Basic " + _TOKEN):
        with pytest.raises(AdminError) as error:
            authorize(_request(authorization=bearer), config, path)
        assert error.value.status == 401 and _TOKEN not in str(error.value)
    config.admin.enabled = False
    with pytest.raises(AdminError):
        authorize(_request(), config, path)
    config.admin.enabled = True
    token.chmod(0o644)
    with pytest.raises(AdminError):
        authorize(_request(), config, path)
    token.chmod(0o600)
    config.admin.token_file = "./token-link"
    (path.parent / "token-link").symlink_to(token)
    with pytest.raises(AdminError):
        authorize(_request(), config, path)
    config.admin.token_file = "./data/admin-token"
    token.write_text("x" * 40)
    with pytest.raises(AdminError):
        authorize(_request(), config, path)


@pytest.mark.parametrize("kwargs", [
    {"client": "192.0.2.1"}, {"host": "localhost:9000"}, {"host": "example.org:8000"},
    {"host": "localhost:8000@evil.test"}, {"origin": "null"}, {"origin": "http://127.0.0.1:8000"},
    {"origin": "https://localhost:8000"}, {"sec-fetch-site": "same-site"},
    {"sec-fetch-site": "cross-site"}, {"forwarded": "for=127.0.0.1"},
    {"x-forwarded-host": "localhost:8000"}, {"x-real-ip": "127.0.0.1"},
    {"method": "PATCH", "content-type": "text/plain"},
    {"method": "PATCH", "content-type": "application/json", "sec-fetch-site": "same-origin"},
])
def test_forbidden_sources(path: Path, kwargs: dict[str, str]) -> None:
    config = load_config(path)
    config.admin.token_file = "test-token"
    token = path.parent / config.admin.token_file
    token.write_text(_TOKEN)
    token.chmod(0o600)
    with pytest.raises(AdminError) as error:
        authorize(_request(**kwargs), config, path)
    assert error.value.status == 403 and error.value.code == "FORBIDDEN"
