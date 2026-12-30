"""Service auth on sandbox_server protected routes."""

import importlib
import os
import sys
import types
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

SRE_AGENT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, SRE_AGENT_ROOT)


@pytest.fixture
def sandbox_app(monkeypatch):
    monkeypatch.setenv("SANDBOX_AUTH_TOKEN", "sandbox-test-token")

    for name, attrs in {
        "agent": ("InteractiveAgentSession", "create_agent_session"),
        "config": ("load_team_config", "TeamConfig"),
        "events": ("StreamEvent", "error_event"),
    }.items():
        stub = types.ModuleType(name)
        for attr in attrs:
            setattr(stub, attr, MagicMock())
        monkeypatch.setitem(sys.modules, name, stub)
    monkeypatch.delitem(sys.modules, "sandbox_server", raising=False)
    return importlib.import_module("sandbox_server")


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

    with patch.object(sandbox_app, "get_or_create_session", side_effect=fake_get_or_create):
        response = client.post(
            "/execute",
            headers={"Authorization": "Bearer sandbox-test-token"},
            json={"prompt": "hello", "thread_id": "t1"},
        )
    assert response.status_code == 200
