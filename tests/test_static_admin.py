"""管理台静态资源、会话入口和离线浏览器契约。"""

import os
from pathlib import Path
import shutil
import subprocess

import pytest


STATIC = Path(__file__).resolve().parents[1] / "src/react_agent/static"


def read(name: str) -> str:
    return (STATIC / name).read_text(encoding="utf-8")


def test_entry_and_return_to_existing_chat() -> None:
    assert 'href="/admin"' in read("index.html")
    assert 'href="/"' in read("admin.html")
    # 返回根页面时复用聊天页已有的会话恢复逻辑，不携带会话或令牌参数。
    assert 'localStorage.getItem("react-agent-session")' in read("app.js")
    assert "loadHistory()" in read("app.js")


def test_local_assets_and_secret_boundary() -> None:
    page, script = read("admin.html"), read("admin.js")
    for name in ("admin.css", "admin.js"):
        assert f'"/static/{name}"' in page and read(name)
    assert 'lang="zh-CN"' in page and 'name="viewport"' in page
    assert "scripts/agent.sh admin-token show" in page
    assert 'type="password"' in page and 'autocomplete="off"' in page
    for forbidden in ("localStorage", "sessionStorage", "document.cookie", "indexedDB",
                      "innerHTML", "console.", "location.search"):
        assert forbidden not in script
    for required in ("Authorization", "Bearer ", '"no-store"', '"beforeunload"',
                     "baseRevision", "expectedStateVersion", "retry_wakeup", "compensate"):
        assert required in script


def test_shared_sse_parser() -> None:
    """两个入口使用同一解析器；最小分片拆开 CRLF、字段名和 JSON。"""
    for html, script in (("index.html", "app.js"), ("admin.html", "admin.js")):
        page = read(html)
        assert page.index('/static/sse.js') < page.index(f'/static/{script}')
        assert 'createSseParser(' in read(script)
    if not shutil.which("node"):
        pytest.skip("未配置 Node，跳过 SSE 单测")
    checks = r"""
const assert = require('node:assert/strict');
(async () => {
  const source = ': ping\r\nevent: assistant_delta\r\ndata: {"content":\r\ndata: "你好"}\r\n\r\n'
    + 'data: 42\r\revent: done\ndata: {}';
  for (const chunks of [[source], [...source]]) {
    const events = [];
    const parser = createSseParser(event => events.push(event));
    for (const chunk of chunks) await parser.push(chunk);
    assert.equal(events.length, 2);
    await parser.finish();
    assert.deepEqual(events, [
      {type:'assistant_delta', data:{content:'你好'}}, {type:'message', data:42}, {type:'done', data:{}},
    ]);
  }
  await assert.rejects(createSseParser(() => {}).push('data: broken\n\n'), SyntaxError);
})().catch(e => { console.error(e); process.exit(1); });
"""
    result = subprocess.run(["node", "-"], input=read("sse.js") + checks, text=True,
                            capture_output=True, timeout=10, check=False)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("scenario", ["home", "settings", "keys", "chat", "guide", "upload", "invalidUpload"])
def test_browser_admin_contract(scenario: str) -> None:
    """本地 Playwright + Chromium；显式配置浏览器时缺依赖应失败而非静默跳过。"""
    if not os.environ.get("CHROMIUM_PATH") and (not shutil.which("node") or subprocess.run(
        ["node", "-e", "require('playwright')"], capture_output=True, check=False,
    ).returncode):
        pytest.skip("未配置 Node Playwright，跳过浏览器验收")
    script = Path(__file__).with_name("static_admin.test.cjs")
    result = subprocess.run(["node", str(script), scenario], text=True, cwd=STATIC,
                            capture_output=True, timeout=60, check=False)
    if result.returncode == 77 and not os.environ.get("CHROMIUM_PATH"):
        pytest.skip("请用 CHROMIUM_PATH 指定本机 Chromium")
    assert result.returncode == 0, result.stdout + result.stderr
