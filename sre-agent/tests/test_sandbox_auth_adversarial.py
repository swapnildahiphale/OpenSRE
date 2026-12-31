"""Adversarial checks for sandbox-router and sandbox_server auth."""

import importlib
import os
import subprocess
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest
import runtime_secrets
import yaml
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
ROUTER_DIR = ROOT / "sandbox-router"
TOKEN = "unit-token-0123456789abcdef0123456789"
DEV_OVERRIDE = "OPENSRE_ALLOW_UNAUTH_LOCAL_DEV"  # pragma: allowlist secret
SECURED = {
    "Authorization": f"Bearer {TOKEN}",
    "X-Sandbox-ID": "investigation-a",
    "X-Sandbox-UID": "uid-a",
}


@pytest.fixture
def auth_env(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT))
    monkeypatch.syspath_prepend(str(ROUTER_DIR))
    monkeypatch.setenv("INVESTIGATE_AUTH_TOKEN", TOKEN)
    monkeypatch.delenv(DEV_OVERRIDE, raising=False)
    monkeypatch.setenv("SANDBOX_NAMESPACE", "ns-test")
    for name in ("service_auth", "sandbox_router", "sandbox_server"):
        monkeypatch.delitem(sys.modules, name, raising=False)


@pytest.fixture
def router(auth_env, monkeypatch):
    module = importlib.import_module("sandbox_router")
    sent = []

    async def fake_send(request, stream=False):
        sent.append(request)
        return httpx.Response(200, content=b"{}", request=request)

    monkeypatch.setattr(module.client, "send", fake_send)
    return TestClient(module.app, raise_server_exceptions=False), sent


@pytest.fixture
def sandbox(auth_env, monkeypatch):
    # setitem restores the real modules, so other test files are unaffected.
    for name, attrs in {
        "agent": ("InteractiveAgentSession", "create_agent_session"),
        "config": ("load_team_config", "TeamConfig"),
        "events": ("StreamEvent", "error_event"),
    }.items():
        stub = types.ModuleType(name)
        for attr in attrs:
            setattr(stub, attr, MagicMock())
        monkeypatch.setitem(sys.modules, name, stub)
    module = importlib.import_module("sandbox_server")
    return TestClient(module.app, raise_server_exceptions=False)


@pytest.mark.parametrize(
    "value",
    ["", "Bearer", "Bearer ", "Bearer x", f"Bearer {TOKEN}x", TOKEN, f"Basic {TOKEN}"],
)
def test_router_rejects_bad_credentials(router, value):
    client, sent = router
    response = client.get("/health", headers={**SECURED, "Authorization": value})
    assert response.status_code in (401, 403)
    assert sent == []


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
def test_schema_routes_not_public(router, sandbox, path):
    assert router[0].get(path).status_code != 200
    assert sandbox.get(path).status_code != 200


def test_every_sandbox_route_but_health_requires_auth(sandbox):
    open_routes = {"/health", "/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"}
    for route in sandbox.app.routes:
        if route.path in open_routes:
            continue
        for method in route.methods - {"HEAD", "OPTIONS"}:
            response = sandbox.request(method, route.path, json={})
            assert response.status_code == 401, route.path


def test_non_ascii_token_is_rejected_cleanly(router):
    client, _ = router
    headers = {**SECURED, "Authorization": "Bearer \u00e9".encode("latin-1")}
    assert client.get("/health", headers=headers).status_code in (401, 403)


@pytest.mark.parametrize(
    "sandbox_id",
    ["investigation-a.evil.com", "investigation-a/../b", "investigation-a@evil", "a"],
)
def test_router_rejects_host_tricks(router, sandbox_id):
    client, sent = router
    response = client.get("/health", headers={**SECURED, "X-Sandbox-ID": sandbox_id})
    assert response.status_code in (400, 403)
    assert sent == []


def test_router_does_not_forward_service_token(router):
    client, sent = router
    assert client.get("/health", headers=SECURED).status_code == 200
    assert TOKEN not in sent[0].headers.get("authorization", "")


def test_router_preserves_query_string(router):
    client, sent = router
    client.post("/cleanup?thread_id=t1", headers=SECURED)
    assert sent[0].url.query == b"thread_id=t1"


@pytest.mark.parametrize("flag", ["", "0", "false", "no"])
def test_startup_fails_closed_without_token(flag):
    env = {**os.environ, DEV_OVERRIDE: flag}
    env["INVESTIGATE_AUTH_TOKEN"] = ""
    code = "import service_auth as m; m.assert_startup_auth_config('x')"
    result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env)
    assert result.returncode != 0


@pytest.mark.parametrize("name", ["INVESTIGATE_AUTH_TOKEN", "SANDBOX_TOKEN_SECRET"])
def test_router_refuses_a_published_token_of_valid_length(name):
    published = max(runtime_secrets._PUBLISHED, key=len)
    assert len(published) >= 32
    good = {"INVESTIGATE_AUTH_TOKEN": "a" * 40, "SANDBOX_TOKEN_SECRET": "b" * 40}
    env = {**os.environ, "SANDBOX_NAMESPACE": "ns", **good}
    run = [sys.executable, "-c", "import sandbox_router"]
    env["PYTHONPATH"] = os.pathsep.join([str(ROOT), str(ROOT / "sandbox-router")])
    assert subprocess.run(run, env=env, capture_output=True).returncode == 0  # pragma: allowlist secret
    refused = subprocess.run(run, env={**env, name: published}, capture_output=True, text=True)  # pragma: allowlist secret
    assert refused.returncode != 0
    assert f"{name} is a value published" in refused.stderr
    assert published not in refused.stderr


def test_compose_declares_each_env_var_once():
    compose = yaml.safe_load((ROOT.parent / "docker-compose.yml").read_text())
    for name, service in compose["services"].items():
        env = service.get("environment")
        if isinstance(env, list):
            keys = [item.split("=", 1)[0] for item in env]
            assert len(keys) == len(set(keys)), name


def test_compose_publishes_no_agent_token_and_no_auth_bypass():
    text = (ROOT.parent / "docker-compose.yml").read_text()
    assert DEV_OVERRIDE not in text
    env = yaml.safe_load(text)["services"]["sre-agent"]["environment"]
    (token,) = [e for e in env if e.startswith("INVESTIGATE_AUTH_TOKEN=")]
    # `make dev` generates it; without one the agent answers 503.
    assert token.partition(":-")[2].rstrip("}") == ""
