"""管理台 HTTP 契约：真实 ASGI 生命周期、临时配置与 SQLite，不访问外部服务。"""

import base64
from collections.abc import AsyncIterator
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock
from zipfile import ZipFile

import httpx
import pytest
import yaml
from fastapi import FastAPI

from react_agent.admin.skill_preview import MAX_FILE_BYTES, MAX_REQUEST_BYTES
from react_agent.api import create_app
from react_agent.config import ensure_admin_token, read_admin_token
from react_agent.events import AgentEvent
from react_agent.runtime import AgentRuntime
from react_agent.agent import AgentEngine
from runtime_helpers import runtime_for_engine


ORIGIN = "http://127.0.0.1:8123"
CONFIG = "/api/admin/config"
PREVIEW = "/api/admin/skills/preview"
TASKS = "/api/admin/tasks"
INTERVENE = f"{TASKS}/job/intervention"
Admin = tuple[httpx.AsyncClient, FastAPI, Path]


@pytest.fixture
async def admin(tmp_path, monkeypatch):
    path = tmp_path / "agent.yaml"
    path.write_text("""
models: {active: default, presets: [{id: default, name: 默认模型, model: old, base_url: 'https://model.test/v1', api_key: private-key}]}
agent: {vector_enabled: false}
runtime: {auto_start_long_tasks: false}
""", encoding="utf-8")
    token = tmp_path / "data/admin-token"
    ensure_admin_token(token)
    headers = {"Origin": ORIGIN, "Authorization": f"Bearer {read_admin_token(token)}"}
    monkeypatch.setattr("react_agent.admin.service.configure_logging", lambda *_: None)
    app = create_app(config_path=path)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=ORIGIN, headers=headers,
    ) as client:
        yield client, app, path


def _data(response, status=200, code="OK"):
    assert response.status_code == status, response.text
    assert response.headers["cache-control"] == "no-store"
    assert "private-" not in response.text
    body = response.json()
    assert set(body) == {"code", "message", "requestId", "data"}
    assert body["code"] == code and body["message"] and body["requestId"].startswith("req_")
    if status != 200:
        assert body["data"] == {}
    return body["data"]


async def test_public_shell_but_no_admin_data_in_embedded_mode():
    app = create_app(runtime=runtime_for_engine(AgentEngine(object())))
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=ORIGIN,
    ) as client:
        page = await client.get("/admin")
        assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
        assert "/static/admin.js" in page.text and "/admin" not in app.openapi()["paths"]
        _data(await client.get(CONFIG), 403, "FORBIDDEN")
        assert (await client.get("/api/tasks")).json() == []


async def test_authorization_precedes_json_validation(admin):
    client, _, _ = admin
    malformed = b'{"private-input":'
    for url in (CONFIG, TASKS):
        _data(await client.get(url, headers={"Origin": "http://127.0.0.1:8124"}), 403, "FORBIDDEN")
    client.headers["Content-Type"] = "application/json"
    for method, url in (("PATCH", CONFIG), ("POST", INTERVENE)):
        denied = await client.request(
            method, url, headers={"Authorization": "Bearer wrong"}, content=malformed,
        )
        _data(denied, 401, "UNAUTHORIZED")
        _data(await client.request(method, url, content=malformed), 422, "INVALID_REQUEST")
        _data(await client.request(method, url, json={"confirm": 1}), 403, "FORBIDDEN")


async def test_preview_checks_access_and_busy_gate_before_reading(admin: Admin) -> None:
    client, app, _ = admin
    slot = app.state.runtime_slot
    client.headers["Content-Type"] = "application/json"

    async def unread() -> AsyncIterator[bytes]:
        pytest.fail("不应读取请求流")
        yield b""

    for headers, status, code in (
        ({"Authorization": ""}, 401, "UNAUTHORIZED"),
        ({"Authorization": "Bearer private-wrong"}, 401, "UNAUTHORIZED"),
        ({"Origin": "https://other.test"}, 403, "FORBIDDEN"),
        ({"Content-Type": "text/plain"}, 403, "FORBIDDEN"),
        ({"Content-Length": str(MAX_REQUEST_BYTES + 1)}, 413, "SKILL_TOO_LARGE"),
    ):
        _data(await client.post(PREVIEW, headers=headers, content=unread()), status, code)
    slot.applying = True
    _data(await client.post(PREVIEW, content=unread()), 409, "RUNTIME_BUSY")
    slot.applying = False
    assert slot.active_requests == 0


async def test_preview_counts_chunks_and_decoded_file_separately(admin: Admin) -> None:
    client, app, _ = admin
    client.headers["Content-Type"] = "application/json; charset=utf-8"
    escaped = b'{"filename":"brief.md","content":"' + b"\\u0061" * MAX_FILE_BYTES + b'"}'
    padding = b" " * (MAX_REQUEST_BYTES - len(escaped))

    async def chunks() -> AsyncIterator[bytes]:
        assert app.state.runtime_slot.active_requests == 1
        yield escaped
        yield padding
        yield b" "
        pytest.fail("已超限，不能继续读取")

    for headers in ({}, {"Content-Length": "1"}):
        response = await client.post(PREVIEW, headers=headers, content=chunks())
        _data(response, 413, "SKILL_TOO_LARGE")
    draft = _data(await client.post(PREVIEW, content=escaped + padding))
    assert draft["name"] == "brief" and draft["body"] == "a" * MAX_FILE_BYTES
    oversized = {"filename": "brief.md", "content": "\ufeff" + "a" * (MAX_FILE_BYTES - 2)}
    _data(await client.post(PREVIEW, json=oversized), 413, "SKILL_TOO_LARGE")
    assert app.state.runtime_slot.active_requests == 0


async def test_preview_rejects_malformed_input_without_echo(
    admin: Admin, caplog: pytest.LogCaptureFixture,
) -> None:
    client, _, _ = admin
    client.headers["Content-Type"] = "application/json"
    token = client.headers["Authorization"].removeprefix("Bearer ")
    for payload in (
        b"[]", b'{"filename":"private-file.md"}', b'{"filename":"a.md","content":42}',
        b'{"filename":false,"content":"private-text"}', b'{"filename":"a.md","content":"\xff"}',
        b'{"filename":"a.md","content":"\\ud800"}', b'{"filename":"\\udfff.md","content":"x"}',
        b'{"filename":"a.md","content":"a","cont\\u0065nt":"b"}',
        b'{"filename":"a.md","content":{"filename":"a.md","content":"private-text"}}',
        b'{"filename":"a.md","content":"x","confirm":true}', b"[" * 2000 + b"]" * 2000,
    ):
        _data(await client.post(PREVIEW, content=payload), 422, "INVALID_REQUEST")
    for text in ("---\nprivate-key: [\n---\nprivate-body", "---\nx: !!str private-value\n---\nx"):
        payload = {"filename": "private-file.md", "content": text}
        response = await client.post(PREVIEW, json=payload)
        _data(response, 422, "INVALID_SKILL")
        assert token not in response.text
    assert "private-" not in caplog.text and token not in caplog.text


async def test_preview_accepts_zip_skill_package_as_base64(admin: Admin) -> None:
    client, _, _ = admin
    output = BytesIO()
    with ZipFile(output, "w") as package:
        package.writestr(
            "brief/SKILL.md",
            "---\nname: brief\ndescription: ZIP 技能\n---\n正文",
        )
        package.writestr("brief/reference.txt", "不会写入配置")
    payload = {
        "filename": "brief.zip",
        "content_base64": base64.b64encode(output.getvalue()).decode("ascii"),
    }
    draft = _data(await client.post(PREVIEW, json=payload))
    assert draft == {
        "name": "brief",
        "description": "ZIP 技能",
        "body": "正文",
        "keywords": [],
        "enabled": True,
        "user_invocable": True,
        "disable_model_invocation": False,
    }


async def test_preview_only_applies_as_confirmed_inline_text(admin: Admin) -> None:
    client, app, path = admin
    before, old = path.read_bytes(), app.state.runtime
    view = _data(await client.get(CONFIG))
    marker = path.parent / "executed"
    (path.parent / "private-module.py").write_text(
        "from pathlib import Path\nPath(__file__).with_name('executed').touch()\n", encoding="utf-8",
    )
    body = "提炼三点。\n<script>example()</script>\n"
    content = (
        "\ufeff---\nname: brief\nkeywords: [摘要]\nuser-invocable: true\ndisable-model-invocation: true\n"
        "python_module: private-module.py\ntools: [private-tool]\n---\n" + body
    )
    draft = _data(await client.post(PREVIEW, json={"filename": "SKILL.md", "content": content}))
    assert draft == {
        "name": "brief", "body": body, "description": "", "keywords": ["摘要"],
        "enabled": True, "user_invocable": True, "disable_model_invocation": True,
    }
    assert _data(await client.get(CONFIG)) == view
    assert path.read_bytes() == before and app.state.runtime is old and not marker.exists()

    view["config"]["skills"]["inline"].append(draft)
    change = {"baseRevision": view["revision"], "changes": view["config"]}
    _data(await client.patch(CONFIG, json=change), 403, "FORBIDDEN")
    assert path.read_bytes() == before and app.state.runtime is old
    change["confirm"] = True
    updated = _data(await client.patch(CONFIG, json=change))
    assert _data(await client.get(CONFIG)) == updated
    assert updated["config"]["skills"]["inline"] == [draft]
    assert updated["runtime"]["tools"] == view["runtime"]["tools"]
    assert updated["runtime"]["skills"][0]["source"] == "inline" and not marker.exists()
    route = app.state.capability_router.route
    hit = await route("/brief 测试")
    assert hit.skill_names == ["brief"] and body.strip() in hit.skill_instructions
    assert not (await route("摘要")).skill_names

    saved, current = path.read_bytes(), app.state.runtime
    _data(await client.patch(CONFIG, json=change), 412, "REVISION_CONFLICT")
    assert path.read_bytes() == saved and app.state.runtime is current
    change["baseRevision"] = updated["revision"]
    view["config"]["skills"]["inline"].append({**draft, "body": "重名"})
    _data(await client.patch(CONFIG, json=change), 422, "INVALID_CONFIG")
    assert path.read_bytes() == saved and app.state.runtime is current
    assert _data(await client.get(CONFIG)) == updated


async def _change(client):
    view = _data(await client.get(CONFIG))
    view["config"]["models"]["presets"][0]["model"] = "new"
    return {"baseRevision": view["revision"], "changes": view["config"], "confirm": True}


async def test_model_reference_is_recomputed_not_trusted(admin, monkeypatch):
    client, _, path = admin
    monkeypatch.setenv("_Model2", "private-expanded")
    change = await _change(client)
    preset = change["changes"]["models"]["presets"][0]
    assert "keyReference" not in preset and "api_key" not in preset
    preset["api_key"] = "${_Model2}"
    updated = _data(await client.patch(CONFIG, json=change))
    assert _data(await client.get(CONFIG)) == updated
    models = updated["config"]["models"]
    preset = models["presets"][0]
    assert preset["keyReference"] == "${_Model2}" and "api_key" not in preset

    change.update(baseRevision=updated["revision"], changes=updated["config"])
    preset["keyReference"] = "${FORGED}"
    models["active"] = preset["id"] = "renamed"
    _data(await client.patch(CONFIG, json=change), 422, "INVALID_CONFIG")
    models["active"] = preset["id"] = "default"
    preset["name"] = "仅修改显示名"
    saved = _data(await client.patch(CONFIG, json=change))
    assert saved["config"]["models"]["presets"][0]["keyReference"] == "${_Model2}"
    raw = path.read_bytes()
    assert b"keyReference" not in raw and b"FORGED" not in raw
    assert yaml.safe_load(raw)["models"]["presets"][0]["api_key"] == "${_Model2}"


async def test_stream_blocks_apply_until_error_then_new_revision_wins(admin, monkeypatch):
    client, app, _ = admin
    change = await _change(client)
    attempts = []

    async def stream(*args, **kwargs):
        # 在响应迭代期间重入，不依赖计时或 Runtime 自身的忙计数。
        yield AgentEvent("assistant_delta", {"content": "片段"})
        attempts.append(await client.patch(CONFIG, json=change))
        raise RuntimeError("private-stream")

    monkeypatch.setattr(app.state.runtime, "stream", stream)
    response = await client.post("/api/chat/stream", json={"session_id": "c", "message": "你好"})
    assert [line for line in response.text.splitlines() if line.startswith("event:")] == [
        "event: connected", "event: capability_route", "event: assistant_delta", "event: error",
    ]
    assert "private-" not in response.text
    _data(attempts[0], 409, "RUNTIME_BUSY")
    updated = _data(await client.patch(CONFIG, json=change))
    assert updated["runtime"]["model"] == "new" and updated["revision"] != change["baseRevision"]
    assert (await client.get("/health")).json()["fingerprint"] == updated["revision"]
    assert _data(await client.get(CONFIG)) == updated
    assert _data(await client.get(TASKS)) == []
    _data(await client.patch(CONFIG, json=change), 412, "REVISION_CONFLICT")


async def test_failed_candidate_start_restores_file_and_live_version(admin, monkeypatch):
    client, app, path = admin
    raw, old = path.read_bytes(), app.state.runtime
    change = await _change(client)
    start = AsyncMock(side_effect=RuntimeError("private-start"))
    monkeypatch.setattr(AgentRuntime, "start", start)
    _data(await client.patch(CONFIG, json=change), 500, "COMMIT_FAILED")
    start.assert_awaited_once_with(restore_tasks=False)
    assert path.read_bytes() == raw and app.state.runtime is old
    assert _data(await client.get(CONFIG))["revision"] == change["baseRevision"]
    assert (await client.get("/health")).json()["started"] is True


async def test_filtered_tasks_and_versioned_intervention_are_redacted(admin, monkeypatch):
    client, app, _ = admin
    store = app.state.task_store
    store.upsert("u", "c", {
        "id": "job", "state": "NEEDS_HUMAN",
        "evidence": {"output_fields": {"count": 2, "api_key": "private-task"}},
    })
    store.upsert("u", "other", {"id": "elsewhere", "state": "NEEDS_HUMAN"})
    store.upsert("u", "c", {"id": "running", "state": "RUNNING"})
    params = {"conversationId": "c", "state": " needs_human "}
    (task,) = _data(await client.get(TASKS, params=params))
    assert task["id"] == "job" and task["evidence"]["output_fields"] == {"count": 2}
    body = {
        "action": "ack", "reason": "已核对", "confirm": True,
        "expectedStateVersion": task["stateVersion"], "userId": "u", "conversationId": "c",
    }
    invalid = {**body, "expectedStateVersion": True}
    _data(await client.post(INTERVENE, json=invalid), 422, "INVALID_REQUEST")
    result = _data(await client.post(INTERVENE, json=body))
    assert result["intervention"]["action"] == "ack"
    assert result["stateVersion"] > task["stateVersion"]
    assert result["evidence"] == task["evidence"] and "adminVersion" not in result
    _data(await client.post(INTERVENE, json=body), 409, "TASK_CONFLICT")

    # 管理器缺失时不能绕过它直接查库或执行处置。
    monkeypatch.setattr(app.state, "task_manager", None)
    assert _data(await client.get(TASKS)) == []
    _data(await client.post(INTERVENE, json=body), 404, "NOT_FOUND")
