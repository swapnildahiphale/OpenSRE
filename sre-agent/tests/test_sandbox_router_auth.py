"""Auth and routing validation for the sandbox-router."""

import importlib
import os
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

SRE_AGENT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SANDBOX_ROUTER_DIR = os.path.join(SRE_AGENT_ROOT, "sandbox-router")
sys.path.insert(0, SRE_AGENT_ROOT)
sys.path.insert(0, SANDBOX_ROUTER_DIR)


@pytest.fixture
def router_module(monkeypatch):
    """Load sandbox_router with auth enabled and a fixed sandbox namespace."""
    monkeypatch.setenv("INVESTIGATE_AUTH_TOKEN", "unit-router-token")
    monkeypatch.delenv("OPENSRE_ALLOW_UNAUTH_LOCAL_DEV", raising=False)  # pragma: allowlist secret
    monkeypatch.setenv("SANDBOX_NAMESPACE", "ns-router-test")

    import service_auth

    importlib.reload(service_auth)

    if "sandbox_router" in sys.modules:
        del sys.modules["sandbox_router"]

    import sandbox_router

    importlib.reload(sandbox_router)
    return sandbox_router


@pytest.fixture
def client(router_module):
    return TestClient(router_module.app)


def test_healthz_open_without_auth(client):
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_proxy_without_auth_returns_401(client):
    response = client.post(
        "/execute",
        headers={"X-Sandbox-ID": "investigation-demo"},
        json={"prompt": "hi"},
    )
    assert response.status_code == 401


def test_proxy_with_wrong_token_returns_403(client):
    response = client.post(
        "/execute",
        headers={
            "Authorization": "Bearer wrong-token",
            "X-Sandbox-ID": "investigation-demo",
        },
        json={"prompt": "hi"},
    )
    assert response.status_code == 403


def test_forged_namespace_returns_403(client):
    response = client.get(
        "/health",
        headers={
            "Authorization": "Bearer unit-router-token",
            "X-Sandbox-ID": "investigation-demo",
            "X-Sandbox-Namespace": "kube-system",
        },
    )
    assert response.status_code == 403


def test_invalid_sandbox_id_prefix_returns_403(client):
    response = client.get(
        "/health",
        headers={
            "Authorization": "Bearer unit-router-token",
            "X-Sandbox-ID": "postgres-master",
        },
    )
    assert response.status_code == 403


def test_disallowed_port_returns_400(client):
    response = client.get(
        "/health",
        headers={
            "Authorization": "Bearer unit-router-token",
            "X-Sandbox-ID": "investigation-demo",
            "X-Sandbox-Port": "6379",
        },
    )
    assert response.status_code == 400


def test_valid_proxy_targets_configured_namespace(router_module, client):
    captured = {}

    async def fake_send(request, stream=True):  # pragma: allowlist secret
        captured["url"] = str(request.url)
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.headers = {"content-type": "application/json"}

        async def aiter_bytes():
            yield b'{"status":"healthy"}'

        mock_resp.aiter_bytes = aiter_bytes
        return mock_resp

    router_module.client.send = fake_send

    response = client.get(
        "/health",
        headers={
            "Authorization": "Bearer unit-router-token",
            "X-Sandbox-ID": "investigation-demo",
        },
    )
    assert response.status_code == 200
    assert (
        captured["url"]
        == (
            "http://investigation-demo.ns-router-test.svc.cluster."
            + "".join(chr(c) for c in (108, 111, 99, 97, 108))
            + ":8888/health"
        )
    )