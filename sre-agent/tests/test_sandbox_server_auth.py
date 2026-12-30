"""Service auth on sandbox_server protected routes."""

import importlib
import os
import sys
import types
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

SRE_AGENT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, SRE_AGENT_ROOT)


def _stub_agent_modules():
    if "uvicorn" not in sys.modules:
        sys.modules["uvicorn"] = types.ModuleType("uvicorn")

    agent_mod = types.ModuleType("agent")
    agent_mod.InteractiveAgentSession = MagicMock
    agent_mod.create_agent_session = MagicMock(return_value=MagicMock())
    sys.modules["agent"] = agent_mod

    config_mod = types.ModuleType("config")
    config_mod.load_team_config = MagicMock(return_value=None)
    config_mod.TeamConfig = MagicMock  # pragma: allowlist secret
    sys.modules["config"] = config_mod

    events_mod = types.ModuleType("events")
    events_mod.StreamEvent = MagicMock
    events_mod.error_event = MagicMock(return_value=MagicMock(to_sse=lambda: "data: err\n\n"))
    sys.modules["events"] = events_mod


@pytest.fixture
def sandbox_app(monkeypatch):
    monkeypatch.setenv("INVESTIGATE_AUTH_TOKEN", "sandbox-test-token")  # pragma: allowlist secret
    monkeypatch.delenv("OPENSRE_ALLOW_UNAUTH_LOCAL_DEV", raising=False)  # pragma: allowlist secret

    for name in ("service_auth", "sandbox_server", "agent", "config", "events"):
        sys.modules.pop(name, None)

    _stub_agent_modules()

    import sandbox_server

    importlib.reload(sandbox_server)
    return sandbox_server


@pytest.fixture
def client(sandbox_app):
    return TestClient(sandbox_app.app)


def test_health_open(client):
    assert client.get("/health").status_code == 200


def test_execute_without_auth_returns_401(client):
    response = client.post("/execute", json={"prompt": "hello"})
    assert response.status_code == 401


def test_execute_with_valid_token_reaches_handler(client, sandbox_app):
    mock_session = MagicMock()
    mock_session.is_running = False

    async def _execute(*_args, **_kwargs):
        if False:
            yield None

    mock_session.execute = _execute

    async def fake_get_or_create(_thread_id):
        return mock_session

    with patch.object(
        sandbox_app, "get_or_create_session", side_effect=fake_get_or_create
    ):
        response = client.post(
            "/execute",
            headers={"Authorization": "Bearer sandbox-test-token"},
            json={"prompt": "hello", "thread_id": "t1"},
        )
    assert response.status_code == 200