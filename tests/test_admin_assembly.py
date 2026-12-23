"""管理配置装配回归。使用临时数据库、内存插件和 HTTP 替身，不请求外部服务。"""

import asyncio
from contextlib import AsyncExitStack
from pathlib import Path
import sys
from types import ModuleType

import httpx
import pytest
import yaml

from react_agent import cli
from react_agent.config import AppConfig, InlineSkillConfig, MCPServerConfig, check_deployment
from react_agent.factory import assemble_runtime
from react_agent.harness import Plugin, PromptSection
from react_agent.skills import SkillLoader
from react_agent.tools.mcp import MCPToolProvider, mcp_http_client_factory


@pytest.fixture
def settings() -> dict:
    """以新模型预设 YAML 为起点，关闭向量下载和长任务。"""
    return {
        "models": {
            "active": "default",
            "presets": [{
                "id": "default",
                "name": "默认模型",
                "model": "default-model",
                "base_url": "https://model.test/v1",
                "api_key": "test",
            }],
        },
        "agent": {"vector_enabled": False, "system_prompt": "基础"},
        "long_tasks": {"enabled": False},
    }


async def test_model_projection_and_prompt_order(settings, tmp_path, monkeypatch):
    path = tmp_path / "agent.yaml"
    config = AppConfig.model_validate(settings)
    assert config.admin.enabled and config.admin.token_path(path) == tmp_path / "data/admin-token"
    assert config.models.active == config.models.selected.id == "default"
    assert config.models.selected.model == config.model.model == "default-model"

    monkeypatch.delenv("UNUSED_T01_KEY", raising=False)
    monkeypatch.setenv("CURRENT_T01_KEY", "test-current-secret")
    settings["models"] = {"active": "fast", "presets": [
        {**settings["models"]["presets"][0], "id": "backup", "api_key": "${UNUSED_T01_KEY}"},
        {**settings["models"]["presets"][0], "id": "fast", "model": "new",
         "api_key": "${CURRENT_T01_KEY}"},
    ]}
    # 同序分段故意逆序写入，验证管理台的 (order, name) 预览规则。
    settings["harness"] = {"prompt_sections": [
        {"name": "乙", "order": 10, "content": "最后"},
        {"name": "一", "order": 10, "content": "中间"},
        {"name": "首段", "order": -1, "content": "开头"},
    ]}
    path.write_text(yaml.safe_dump(settings), encoding="utf-8")
    config = check_deployment(path)
    assert config.models.selected.api_key == "${CURRENT_T01_KEY}"
    assert config.models.presets[0].api_key == "${UNUSED_T01_KEY}"
    assert "test-current-secret" not in repr(config)
    built = await assemble_runtime(config, tmp_path)
    try:
        assert built.engine.model.config.model == "new"
        assert built.engine.model.config.api_key == "test-current-secret"
        expected = "基础\n\n开头\n\n中间\n\n最后"
        assert built.prompt_composer.compose(config.agent.system_prompt) == expected
        assert await built.prompt_composer.acompose(config.agent.system_prompt) == expected
    finally:
        await built.close()


@pytest.mark.parametrize("active, ids, extra", [
    ("missing", ["a"], {}), ("a", ["a", "a"], {}), ("a", [], {}),
    ("a", ["a"], {"temperature": float("nan")}), ("a", ["a"], {"timeout_seconds": 0}),
])
def test_invalid_presets_are_rejected(settings, active, ids, extra):
    settings["models"] = {"active": active, "presets": [
        {**settings["models"]["presets"][0], **extra, "id": name} for name in ids
    ]}
    with pytest.raises(ValueError):
        AppConfig.model_validate(settings)


async def test_inline_skills_are_plain_text_and_obey_routing(settings, tmp_path):
    body = "---\npython_module: missing.py\n---\n正文"
    settings["skills"] = {"inline": [
        {"name": "brief", "keywords": ["摘要"], "body": body, "disable_model_invocation": True},
        {"name": "hidden", "body": "隐藏", "disable_model_invocation": True, "user_invocable": False},
        {"name": "off", "body": "停用", "enabled": False},
    ]}
    config = AppConfig.model_validate(settings)
    built = await assemble_runtime(config, tmp_path)
    try:
        assert [s.name for s in built.skills] == ["brief", "hidden"]
        skill = built.skills[0]
        assert skill.source_path is None and skill.tool_names == []
        assert skill.load_instructions() == body and body not in repr(skill)
        route = built.capability_router.route
        for query in ("摘要", "/hidden", "/off"):
            assert not (await route(query)).skill_instructions
        hit = await route("/brief 摘要")
        assert hit.skill_names == ["brief"] and body in hit.skill_instructions
        config.agent.capability_skill_token_budget = 0
        assert not (await route("/brief")).skill_instructions
    finally:
        await built.close()


def test_inline_rejects_code_fields_empty_body_and_duplicate_sources(tmp_path):
    with pytest.raises(ValueError):
        InlineSkillConfig(name="brief", body="内容", python_module="demo.py")
    with pytest.raises(ValueError):
        InlineSkillConfig(name="brief", body="  \n")
    skill = InlineSkillConfig(name="brief", body="内容")
    markdown = tmp_path / "brief.md"
    markdown.write_text("# 旧说明", encoding="utf-8")
    with pytest.raises(ValueError, match="名称冲突"):
        SkillLoader([markdown], inline=[skill]).load()
    with pytest.raises(ValueError, match="名称冲突"):
        SkillLoader([], inline=[skill, skill]).load()


async def test_disabled_modules_and_candidate_isolation(settings, tmp_path, monkeypatch):
    module = ModuleType("t01_memory_plugin")
    module.PLUGIN = Plugin("welcome", prompt_sections=[PromptSection("hello", "问候")],
                           mcp_servers=[{"name": "offline", "enabled": False}])
    monkeypatch.setitem(sys.modules, module.__name__, module)
    (tmp_path / "bad.py").write_text("raise AssertionError('禁用模块不可导入')", encoding="utf-8")
    modules = [module.__name__, "./bad.py"]
    harness = {
        "plugin_modules": modules, "disabled_modules": ["./bad.py"], "enabled_plugins": [],
        # 没有名字的旧分段按自身下标补名，即使有插件，也应排在 config-0a 前面。
        "prompt_sections": [{"content": "旧分段"}, {"name": "config-0a", "content": "第二段"}],
    }
    settings["harness"] = harness
    async with AsyncExitStack() as stack:
        current = await assemble_runtime(AppConfig.model_validate(settings), tmp_path)
        stack.push_async_callback(current.close)
        assert current.prompt_composer.compose() == "旧分段\n\n第二段\n\n问候" and not current.providers
        harness["enabled_plugins"] = ["another"]
        candidate = await assemble_runtime(AppConfig.model_validate(settings), tmp_path)
        stack.push_async_callback(candidate.close)
        assert not candidate.plugin_registry.list()
        assert candidate.prompt_composer.compose() == "旧分段\n\n第二段"
        assert module.PLUGIN.enabled and current.plugin_registry.get("welcome").enabled
        harness.update(disabled_modules=modules, enabled_plugins=[])
        config = AppConfig.model_validate(settings)
        disabled = await assemble_runtime(config, tmp_path)
        stack.push_async_callback(disabled.close)
        assert config.harness.plugin_modules == modules and not disabled.plugin_registry.names()
        harness["disabled_modules"] = ["unknown"]
        with pytest.raises(ValueError, match="disabled_modules"):
            AppConfig.model_validate(settings)


async def test_disabled_mcp_skips_preflight_and_connection(settings, tmp_path, monkeypatch):
    monkeypatch.setattr("react_agent.config.find_spec", lambda _: None)
    monkeypatch.delenv("MISSING_T01_TOKEN", raising=False)
    server = {"name": "off", "enabled": False, "env": {"TOKEN": "${MISSING_T01_TOKEN}"}}
    settings["tools"] = {"mcp_servers": [server]}
    path = tmp_path / "agent.yaml"
    path.write_text(yaml.safe_dump(settings), encoding="utf-8")
    built = await assemble_runtime(check_deployment(path), tmp_path)
    try:
        assert not built.providers
        assert await MCPToolProvider(MCPServerConfig(**server)).connect() == []
    finally:
        await built.close()
    del server["enabled"]
    path.write_text(yaml.safe_dump(settings), encoding="utf-8")
    with pytest.raises(ValueError, match="MISSING_T01_TOKEN"):
        check_deployment(path)
    server.update(command="demo", env={})
    path.write_text(yaml.safe_dump(settings), encoding="utf-8")
    with pytest.raises(ValueError, match="缺少 MCP 依赖"):
        check_deployment(path)


@pytest.mark.parametrize("target", ["https://other.test/mcp", "https://one.test:9443/mcp", "http://one.test/mcp"])
async def test_mcp_redirect_never_forwards_sensitive_headers(target):
    """即使 SDK 手工跟随跳转或 SSE 指定其他提交地址，也不能发出第二个跨源请求。"""
    received = []
    url = "https://one.test/mcp"

    def handle(request):
        received.append(str(request.url))
        assert request.headers["X-Custom-Key"] == "test-secret"
        return httpx.Response(307, headers={"Location": target})

    async with mcp_http_client_factory(url)(
        headers={"Authorization": "Bearer test", "X-Custom-Key": "test-secret"},
        transport=httpx.MockTransport(handle),
    ) as client:
        response = await client.get(url)
        assert not client.follow_redirects and response.status_code == 307
        with pytest.raises(ValueError, match="不同源"):
            await client.send(response.next_request)
        with pytest.raises(ValueError, match="不同源"):
            await client.post(target)
        await client.post("https://one.test:443/messages")
    assert received == [url, "https://one.test/messages"]


@pytest.mark.parametrize("transport", ["sse", "http", "streamable_http", "streamablehttp"])
async def test_mcp_sdk_redirect_is_blocked_before_second_request(monkeypatch, transport):
    """只替换网络传输层，让可选 SDK 真实执行首次握手和重定向处理。"""
    pytest.importorskip("mcp")
    received = []
    url = "https://one.test/mcp"

    async def redirect(self, request):
        received.append((str(request.url), request.headers.get("X-Custom-Key")))
        return httpx.Response(307, headers={"Location": "https://other.test/mcp"})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", redirect)
    provider = MCPToolProvider(MCPServerConfig(
        name="demo", url=url, transport=transport, reconnect=False,
        headers={"X-Custom-Key": "test-secret"},
    ))
    try:
        # AnyIO 可能用异常组包装 HTTPStatusError。超时和根本未发起请求均不能算成功。
        with pytest.raises(Exception) as error:
            await asyncio.wait_for(provider.connect(), timeout=3)
        assert not isinstance(error.value, asyncio.TimeoutError)
        assert received == [(url, "test-secret")]
    finally:
        await provider.close()


def test_serve_ignores_proxy_headers(settings, tmp_path, monkeypatch):
    path = tmp_path / "agent.yaml"
    path.write_text(yaml.safe_dump(settings), encoding="utf-8")
    options = {}
    # 只验证 CLI 传给 Uvicorn 的安全参数，整站启动由脚本集成测试覆盖。
    fake_api = ModuleType("react_agent.api")
    fake_api.create_app = lambda **kwargs: object()
    monkeypatch.setitem(sys.modules, "react_agent.api", fake_api)
    monkeypatch.setattr(sys, "argv", ["agent", "--config", str(path), "serve"])
    monkeypatch.setattr(cli, "configure_logging", lambda *_: None)
    monkeypatch.setattr(cli.uvicorn, "run", lambda app, **kwargs: options.update(kwargs))
    cli.main()
    assert options["proxy_headers"] is False
