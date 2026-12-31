"""Remote-cluster commands from a sandbox: router /gateway routes and the client."""

import importlib
import importlib.util
import json
import sys
import types
from pathlib import Path

import httpx
import pytest
import sandbox_tokens
from fastapi.testclient import TestClient
from sandbox_tokens import gateway_token, sandbox_token

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".claude/skills/infrastructure-kubernetes/scripts"
NS = "ns-test"
SERVICE_TOKEN = "unit-service-token-0123456789abcdef0123"
SECRET = "unit-token-secret-0123456789abcdef0123456789"
INTERNAL = "unit-internal-secret-0123456789abcdef"
COMMAND = {"cluster_id": "c1", "org_id": "org-a", "command": "list_pods", "params": {}}


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def load_router(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "sandbox-router"))
    monkeypatch.setenv("INVESTIGATE_AUTH_TOKEN", SERVICE_TOKEN)
    monkeypatch.setenv("SANDBOX_TOKEN_SECRET", SECRET)
    monkeypatch.setenv("SANDBOX_NAMESPACE", NS)
    monkeypatch.delenv("OPENSRE_ALLOW_UNAUTH_LOCAL_DEV", raising=False)  # pragma: allowlist secret

    def load(url="http://gateway:8085", internal=INTERNAL):
        monkeypatch.setenv("K8S_GATEWAY_URL", url)
        monkeypatch.setenv("INTERNAL_SERVICE_SECRET", internal)
        for name in ("service_auth", "sandbox_router"):
            monkeypatch.delitem(sys.modules, name, raising=False)
        module = importlib.import_module("sandbox_router")
        sent = []

        def upstream(request):
            sent.append(request)
            return httpx.Response(200, json={"ok": 1, "result": {"pods": []}, "clusters": []})

        client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
        monkeypatch.setattr(module, "client", client)
        return types.SimpleNamespace(http=TestClient(module.app), sent=sent)

    return load


def test_command_runs_with_the_internal_secret_added_by_the_router(load_router):
    router = load_router()
    token = gateway_token(SECRET, NS, "investigation-a", "org-a")
    response = router.http.post("/gateway/internal/execute", headers=bearer(token), json=COMMAND)
    assert response.json()["result"] == {"pods": []}
    (request,) = router.sent
    assert str(request.url) == "http://gateway:8085/internal/execute"
    assert request.headers["x-internal-service"] == INTERNAL
    assert "authorization" not in request.headers
    assert json.loads(request.content)["org_id"] == "org-a"


def test_other_org_is_refused(load_router):
    router = load_router()
    auth = bearer(gateway_token(SECRET, NS, "investigation-a", "org-b"))
    for response in (
        router.http.post("/gateway/internal/execute", headers=auth, json=COMMAND),
        router.http.get("/gateway/internal/clusters", headers=auth, params={"org_id": "org-a"}),
        router.http.get("/gateway/internal/clusters", headers=auth),
    ):
        assert response.status_code == 403
    assert router.sent == []


def test_other_credentials_are_refused(load_router, monkeypatch):
    router = load_router()
    valid = gateway_token(SECRET, NS, "investigation-a", "org-a")
    other_org = gateway_token(SECRET, NS, "investigation-a", "org-b")
    foreign = gateway_token("x" * 32, NS, "investigation-a", "org-a")
    with monkeypatch.context() as m:
        m.setattr(sandbox_tokens, "GATEWAY_TOKEN_TTL_SECONDS", -1)
        expired = gateway_token(SECRET, NS, "investigation-a", "org-a")
    for token in (
        SERVICE_TOKEN,
        INTERNAL,
        sandbox_token(SECRET, NS, "investigation-a", "uid"),
        foreign,
        expired,
        gateway_token(SECRET, "other-ns", "investigation-a", "org-a"),
        other_org.split(".")[0] + "." + valid.split(".")[1],
        valid[:-1],
        ".",
    ):
        response = router.http.post(
            "/gateway/internal/execute", headers=bearer(token), json=COMMAND
        )
        assert response.status_code == 403, token
    assert router.http.post("/gateway/internal/execute", json=COMMAND).status_code == 401
    assert router.sent == []


def test_gateway_token_opens_nothing_else_on_the_router(load_router):
    router = load_router()
    auth = bearer(gateway_token(SECRET, NS, "investigation-a", "org-a"))
    target = {"X-Sandbox-ID": "investigation-b", "X-Sandbox-UID": "uid"}
    for path in ("/execute", "/claim", "/gateway/internal/other"):
        response = router.http.post(path, headers={**auth, **target}, json={})
        assert response.status_code == 403, path
    assert router.sent == []


@pytest.mark.parametrize("number", ["Infinity", "-Infinity", "NaN", "1e999"])
@pytest.mark.parametrize("field", ["timeout", "params"])
def test_non_finite_numbers_are_rejected_not_a_server_error(load_router, field, number):
    router = load_router()
    token = gateway_token(SECRET, NS, "investigation-a", "org-a")
    value = number if field == "timeout" else f'{{"tail": {number}}}'
    body = json.dumps({**COMMAND, field: "VALUE"}).replace('"VALUE"', value)
    headers = {**bearer(token), "Content-Type": "application/json"}
    response = router.http.post("/gateway/internal/execute", headers=headers, content=body)
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", field]
    assert router.sent == []


def test_gateway_requests_are_logged_without_the_token(load_router, capsys):
    router = load_router()
    token = gateway_token(SECRET, NS, "investigation-a", "org-a")
    path = "/gateway/internal/execute"
    router.http.post(path, headers=bearer(token), json=COMMAND)
    router.http.post(path, headers=bearer(token), json={**COMMAND, "org_id": "org-b"})
    router.http.post(path, headers=bearer(token), json={**COMMAND, "cluster_id": "c\nforged"})
    router.http.get("/gateway/internal/clusters?org_id=org-a", headers=bearer(token))
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 4
    assert all("sandbox='investigation-a' org='org-a'" in line for line in lines)
    assert "cluster_id='c1'" in lines[0]
    assert "requested_org='org-b'" in lines[1]
    assert not any(part in line for line in lines for part in (*token.split("."), INTERNAL))


def test_unconfigured_gateway_is_a_clear_error(load_router):
    router = load_router(url="", internal="")
    auth = bearer(gateway_token(SECRET, NS, "investigation-a", "org-a"))
    response = router.http.post("/gateway/internal/execute", headers=auth, json=COMMAND)
    assert (response.status_code, response.json()["detail"]) == (
        503,
        "k8s-gateway is not configured",
    )


def test_gateway_without_internal_secret_stops_startup(load_router):
    with pytest.raises(SystemExit, match="INTERNAL_SERVICE_SECRET"):
        load_router(internal="")


@pytest.fixture
def client_headers(monkeypatch):
    spec = importlib.util.spec_from_file_location("gw_client", SCRIPTS / "k8s_gateway_client.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.delenv("K8S_GATEWAY_TOKEN", raising=False)
    monkeypatch.delenv("INTERNAL_SERVICE_SECRET", raising=False)
    return module._gateway_internal_headers


def test_client_prefers_the_sandbox_token(client_headers, monkeypatch):
    with pytest.raises(RuntimeError, match="K8S_GATEWAY_TOKEN"):
        client_headers()
    monkeypatch.setenv("INTERNAL_SERVICE_SECRET", INTERNAL)
    assert client_headers() == {"X-Internal-Service": INTERNAL}
    monkeypatch.setenv("K8S_GATEWAY_TOKEN", "scoped")
    assert client_headers() == bearer("scoped")
