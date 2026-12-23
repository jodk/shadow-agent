"""从管理台提供的静态指南取样，只在临时项目装配和调用插件。"""

import html
import os
from pathlib import Path
import re
import subprocess
import sys

import httpx
import pytest
from starlette.datastructures import State

from react_agent.admin.service import RuntimeSlot
from react_agent.api import create_app


@pytest.fixture
async def guide(tmp_path: Path) -> str:
    """通过真实静态挂载读取指南，不启动服务或加载默认配置。"""
    app = create_app(config_path=tmp_path / "demo.yaml")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
    ) as client:
        page = await client.get("/static/plugin-guide.html")
        assert page.status_code == 200
        for suffix in ("css", "js"):
            path = f"/static/plugin-guide.{suffix}"
            assert f'"{path}"' in page.text
            asset = await client.get(path)
            assert asset.status_code == 200 and asset.text.strip()
            assert "/api/admin" not in asset.text
        return page.text


def _snippet(page: str, name: str) -> str:
    """复制区仅含转义后的文本；保留缩进和换行，与 textContent 一致。"""
    match = re.search(rf'<pre\b[^>]*><code id="{name}">([^<]+)</code></pre>', page)
    assert match, f"缺少纯文本代码块：{name}"
    return html.unescape(match[1])


def test_offline_example(guide: str, tmp_path: Path) -> None:
    """执行指南的离线自检，不依赖当前目录或可编辑安装。"""
    (tmp_path / "greet.py").write_text(_snippet(guide, "greet-source"), encoding="utf-8")
    command = _snippet(guide, "greet-check")
    assert command.startswith("python - <<'PY'\n") and command.rstrip().endswith("\nPY")
    source = command.split("\n", 1)[1].rstrip().removesuffix("\nPY")
    result = subprocess.run(
        [sys.executable, "-B", "-"], input=source, cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")},
        text=True, capture_output=True, timeout=30, check=True,
    )
    assert result.stdout.strip() == "你好，小林！"


@pytest.mark.parametrize("names", [[], ["welcome"]])
async def test_apply_greet_and_disable(
    guide: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, names: list[str],
) -> None:
    """复用管理台的完整草稿与版本切换，验证筛选、授权、贡献和停用。"""
    monkeypatch.setattr("react_agent.admin.service.configure_logging", lambda *_: None)
    path = tmp_path / "demo.yaml"
    path.write_text(
        "models: {active: default, presets: [{id: default, name: 默认模型, base_url: 'http://127.0.0.1:1/v1', api_key: offline, model: demo}]}\n"
        "agent: {vector_enabled: false, always_tools: [greet]}\n"
        "long_tasks: {enabled: false}\n",
        encoding="utf-8",
    )
    module = tmp_path / "greet.py"
    module.write_text(_snippet(guide, "greet-source"), encoding="utf-8")
    slot = RuntimeSlot(path, State())
    await slot.start()
    try:
        view = slot.project()
        draft = view["config"]
        draft["harness"].update(plugin_modules=["./greet.py"], enabled_plugins=names)
        active = await slot.apply({
            "baseRevision": view["revision"], "changes": draft, "confirm": True,
        })
        plugin, = active["runtime"]["plugins"]
        assert plugin["name"] == "welcome" and plugin["enabled"]
        assert plugin["tools"] == ["greet"] and "greet" in active["runtime"]["tools"]

        built = slot.current.built
        allowed = set((await built.capability_router.route("你好")).tool_names)
        assert "greet" in allowed
        assert "问候时使用 greet。" in await built.prompt_composer.acompose(tools=allowed)
        execute = built.engine.tools.execute
        assert not (await execute("greet", {"name": "小林"}, allowed_names=set())).ok
        result = await execute("greet", {"name": "小林"}, allowed_names=allowed)
        assert result.ok and result.value == "你好，小林！"
        assert result.append_context == ["保留称呼"]

        module.write_text("raise AssertionError('停用时不得导入')\n", encoding="utf-8")
        draft = active["config"]
        draft["harness"]["disabled_modules"] = ["./greet.py"]
        disabled = await slot.apply({
            "baseRevision": active["revision"], "changes": draft, "confirm": True,
        })
        assert disabled == slot.project()
        assert disabled["config"]["harness"]["plugin_modules"] == ["./greet.py"]
        assert disabled["config"]["harness"]["disabled_modules"] == ["./greet.py"]
        assert not disabled["runtime"]["plugins"] and "greet" not in disabled["runtime"]["tools"]
    finally:
        await slot.close()
