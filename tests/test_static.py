from pathlib import Path

from fastapi.testclient import TestClient

from react_agent.agent import AgentEngine
from react_agent.api import create_app
from react_agent.model import AssistantMessage, ModelResponse
from runtime_helpers import runtime_for_engine


class Model:
    async def complete(self, messages, tools):
        return ModelResponse(message=AssistantMessage(content="ok"))


def test_home_page_contains_chat_controls(tmp_path: Path) -> None:
    app = create_app(runtime=runtime_for_engine(AgentEngine(Model())), config_path=tmp_path / "config.yaml")
    with TestClient(app) as client:
        response = client.get("/")

    assert response.status_code == 200
    assert 'id="message-input"' in response.text
    assert 'id="send-button"' in response.text
    assert 'id="clear-button"' in response.text
    assert 'id="session-list"' in response.text
    assert 'id="new-session-button"' in response.text
    assert 'id="turn-input-tokens"' in response.text
    assert 'id="turn-output-tokens"' in response.text
    assert 'id="turn-total-tokens"' in response.text
    assert 'id="session-total-tokens"' in response.text
    assert 'src="/static/app.js"' in response.text
    assert "/static/vendor/marked.umd.js" in response.text
    assert "/static/vendor/purify.min.js" in response.text
    assert "/static/vendor/katex.min.js" in response.text


def test_home_page_exposes_permission_mode_selector(tmp_path: Path) -> None:
    app = create_app(runtime=runtime_for_engine(AgentEngine(Model())), config_path=tmp_path / "config.yaml")
    with TestClient(app) as client:
        html = client.get("/").text

    assert 'id="permission-button"' in html
    assert 'data-permission-mode="full_access"' in html
    assert 'data-permission-mode="ask_for_approval"' in html
    script = (Path(__file__).resolve().parents[1] / "src/react_agent/static/app.js").read_text(
        encoding="utf-8"
    )
    assert "/permissions" in script
    assert "permission_mode" in script
