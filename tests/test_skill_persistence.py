"""经管理 API 预览并应用文本技能，验证重启后的权限和失败时的原版本。"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from copy import deepcopy
from pathlib import Path

import httpx
import pytest
import yaml
from fastapi import FastAPI

from react_agent.api import create_app
from react_agent.config import ensure_admin_token, read_admin_token


ORIGIN = "http://127.0.0.1:8123"
CONFIG = "/api/admin/config"
PREVIEW = "/api/admin/skills/preview"


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr("react_agent.admin.service.configure_logging", lambda *_: None)
    (tmp_path / "skills").mkdir()
    ensure_admin_token(tmp_path / "data/admin-token")
    path = tmp_path / "agent.yaml"
    path.write_text(
        "models: {active: default, presets: [{id: default, name: 默认模型, model: demo, base_url: 'http://127.0.0.1:1/v1', api_key: offline}]}\n"
        "agent: {vector_enabled: false}\n"
        "long_tasks: {enabled: false}\n"
        "skills: {directories: [./skills]}\n",
        encoding="utf-8",
    )
    return path


@asynccontextmanager
async def _start(path: Path) -> AsyncIterator[tuple[httpx.AsyncClient, FastAPI]]:
    """每次重新建应用和客户端，仅通过临时项目文件传递状态。"""
    token = read_admin_token(path.parent / "data/admin-token")
    app = create_app(config_path=path)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=ORIGIN,
        headers={"Origin": ORIGIN, "Authorization": f"Bearer {token}"},
    ) as client:
        yield client, app


def _data(response: httpx.Response) -> dict:
    assert response.status_code == 200, response.text
    assert response.json()["code"] == "OK"
    return response.json()["data"]


def _append(view: dict, draft: dict) -> dict:
    changes = deepcopy(view["config"])
    changes["skills"]["inline"].append(draft)
    return {"baseRevision": view["revision"], "changes": changes, "confirm": True}


class TestSkillPersistence:
    @pytest.mark.parametrize(
        "flags,enabled,user,block_model",
        [
            pytest.param("", True, True, False, id="plain"),
            pytest.param(
                "user-invocable: true\ndisable-model-invocation: true",
                True, True, True, id="manual-only",
            ),
            pytest.param(
                "user_invocable: false\ndisable_model_invocation: true",
                True, False, True, id="neither",
            ),
            pytest.param("enabled: false", False, True, False, id="disabled"),
        ],
    )
    async def test_preview_apply_restart(
        self, project: Path, flags: str, enabled: bool, user: bool, block_model: bool,
    ) -> None:
        body = "\n# 提炼三点\r\n---\r\n保留正文末尾空格  \r\n"
        prefix = (
            "\ufeff---\nname: brief\nwhenToUse: 总结\ntriggers: [digestqa]\n"
            f"{flags}\npython_module: ignored.py\ntools: [ignored]\n---\n"
        ) if flags else ""
        upload = {
            "filename": "SKILL.md" if flags else "brief.md",
            "content": prefix + body,
        }
        expected = {
            "name": "brief", "body": body, "description": "总结" if flags else "",
            "keywords": ["digestqa"] if flags else [], "enabled": enabled,
            "user_invocable": user, "disable_model_invocation": block_model,
        }

        async with _start(project) as (client, app):
            before = _data(await client.get(CONFIG))
            raw = project.read_bytes()
            draft = _data(await client.post(PREVIEW, json=upload))
            assert draft == expected
            assert project.read_bytes() == raw
            assert _data(await client.get(CONFIG)) == before
            assert not (await app.state.capability_router.route("/brief")).skill_names
            saved = _data(await client.patch(CONFIG, json=_append(before, draft)))
            assert saved["revision"] != before["revision"]
            assert saved["runtime"]["tools"] == before["runtime"]["tools"]

        assert yaml.safe_load(project.read_bytes())["skills"]["inline"] == [expected]
        async with _start(project) as (client, app):
            fresh = _data(await client.get(CONFIG))
            assert fresh == saved
            assert fresh["config"]["skills"]["inline"] == [expected]
            loaded = fresh["runtime"]["skills"]
            if enabled:
                skill, = loaded
                assert skill["name"] == "brief" and skill["source"] == "inline"
                assert skill["user_invocable"] is user
                assert skill["disable_model_invocation"] is block_model
            else:
                assert loaded == []

            route = app.state.capability_router.route
            explicit = await route("/brief 测试")
            automatic = await route("digestqa" if flags else "brief")
            assert explicit.skill_names == (["brief"] if enabled and user else [])
            assert automatic.skill_names == (["brief"] if enabled and not block_model else [])
            if enabled and user:
                assert body.strip() in explicit.skill_instructions

    @pytest.mark.parametrize("edit", [
        {"name": "bad name"}, {"body": " \n"}, {"python_module": "ignored.py"},
        {"tools": ["ignored"]}, {"user_invocable": "false"},
    ])
    async def test_patch_revalidates_edited_preview(self, project: Path, edit: dict) -> None:
        async with _start(project) as (client, app):
            raw, runtime = project.read_bytes(), app.state.runtime
            before = _data(await client.get(CONFIG))
            upload = {"filename": "brief.md", "content": "已预览的正文"}
            draft = _data(await client.post(PREVIEW, json=upload))
            response = await client.patch(CONFIG, json=_append(before, draft | edit))

            assert response.status_code == 422
            assert response.json()["code"] == "INVALID_CONFIG"
            assert project.read_bytes() == raw and app.state.runtime is runtime
            assert _data(await client.get(CONFIG)) == before

    async def test_directory_collision_preserves_old_route_and_allows_retry(
        self, project: Path,
    ) -> None:
        source = project.parent / "skills/original/SKILL.md"
        source.parent.mkdir()
        original = "---\nname: brief\n---\n目录原文"
        source.write_text(original, encoding="utf-8")

        async with _start(project) as (client, app):
            raw, runtime = project.read_bytes(), app.state.runtime
            before = _data(await client.get(CONFIG))
            upload = {"filename": "brief.md", "content": "新上传的正文"}
            draft = _data(await client.post(PREVIEW, json=upload))
            response = await client.patch(CONFIG, json=_append(before, draft))

            assert response.status_code == 500
            assert response.json()["code"] == "BUILD_FAILED"
            assert project.read_bytes() == raw and app.state.runtime is runtime
            assert source.read_text(encoding="utf-8") == original
            assert _data(await client.get(CONFIG)) == before
            hit = await app.state.capability_router.route("/brief 测试")
            assert "目录原文" in hit.skill_instructions
            assert upload["content"] not in hit.skill_instructions

            # 失败没有消耗原版本或锁住写入口，改名后可用同一版本再次提交。
            draft["name"] = "revised"
            saved = _data(await client.patch(CONFIG, json=_append(before, draft)))
            assert {s["name"] for s in saved["runtime"]["skills"]} == {"brief", "revised"}
            hit = await app.state.capability_router.route("/revised")
            assert upload["content"] in hit.skill_instructions
