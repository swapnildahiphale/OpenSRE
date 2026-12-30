"""Per-sandbox credentials: isolation, warm-pool claims, manifests, fail-fast."""

import importlib
import importlib.util
import json
import subprocess
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest
import requests
import sandbox_manager as sm
import yaml
from fastapi.testclient import TestClient
from kubernetes.client.rest import ApiException
from sandbox_tokens import claim_token, load_token_secret, sandbox_token

ROOT = Path(__file__).resolve().parents[1]
NS = "ns-test"
SERVICE_TOKEN = "unit-service-token-0123456789abcdef0123"
SECRET = "unit-token-secret-0123456789abcdef0123456789"
RUN = {"prompt": "hi", "thread_id": "t1"}
CLAIM = {"jwt_token": "jwt", "thread_id": "t", "tenant_id": "o", "team_id": "m"}


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(autouse=True)  # pragma: allowlist secret
def env(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "sandbox-router"))
    monkeypatch.setenv("INVESTIGATE_AUTH_TOKEN", SERVICE_TOKEN)
    monkeypatch.setenv("SANDBOX_TOKEN_SECRET", SECRET)
    monkeypatch.setenv("SANDBOX_NAMESPACE", NS)
    monkeypatch.setenv("SANDBOX_ROUTER_BASE_URL", "http://router")
    for name in (
        "OPENSRE_ALLOW_UNAUTH_LOCAL_DEV",  # pragma: allowlist secret
        "ROUTER_LOCAL_PORT",  # pragma: allowlist secret
        "SANDBOX_CLAIM_DIRECT",
        "SANDBOX_CLAIM_TOKEN_FILE",
        "WARMPOOL_TEMPLATE_NAMESPACE",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(sm.time, "sleep", lambda _s: None)


@pytest.fixture
def load_sandbox(monkeypatch, tmp_path):
    """Load independent sandbox_server instances, one per simulated pod."""
    for name, attrs in {
        "agent": ("InteractiveAgentSession", "create_agent_session"),
        "config": ("load_team_config", "TeamConfig"),
        "events": ("StreamEvent", "error_event"),
    }.items():
        stub = types.ModuleType(name)
        for attr in attrs:
            setattr(stub, attr, MagicMock())
        monkeypatch.setitem(sys.modules, name, stub)

    class Session:
        is_running = False

        async def execute(self, prompt, images=None):
            yield "ran"

    async def get_session(_thread_id):
        return Session()

    def load(name, *, token="", claim_file=None):
        with monkeypatch.context() as m:
            m.setenv("SANDBOX_AUTH_TOKEN", token)
            if claim_file:
                m.setenv("SANDBOX_CLAIM_TOKEN_FILE", str(claim_file))
            spec = importlib.util.spec_from_file_location(
                f"sandbox_server_{name}", ROOT / "sandbox_server.py"
            )
            module = importlib.util.module_from_spec(spec)
            # pydantic resolves annotations through sys.modules
            monkeypatch.setitem(sys.modules, spec.name, module)
            spec.loader.exec_module(module)
        monkeypatch.setattr(module, "StreamEvent", type("StreamEvent", (), {}))
        monkeypatch.setattr(module, "get_or_create_session", get_session)
        return module

    return load


@pytest.fixture
def router_module(monkeypatch):
    for name in ("service_auth", "sandbox_router"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    return importlib.import_module("sandbox_router")


@pytest.fixture
def cluster(router_module, load_sandbox, monkeypatch):
    """A real router in front of two real sandbox servers, keyed by host name."""
    names = ("investigation-a", "investigation-b")
    tokens = {n: sandbox_token(SECRET, NS, n) for n in names}
    apps = {n: load_sandbox(n[-1], token=tokens[n]).app for n in names}

    async def dispatch(request, stream=False):
        app = apps[request.url.host.split(".")[0]]
        response = await httpx.ASGITransport(app=app).handle_async_request(request)
        await response.aread()
        return response

    monkeypatch.setattr(router_module.client, "send", dispatch)
    return types.SimpleNamespace(
        router=TestClient(router_module.app),
        pods={n: TestClient(app) for n, app in apps.items()},
        tokens=tokens,
    )


# --- isolation -------------------------------------------------------------


def test_agent_reaches_each_sandbox_through_router(cluster):
    for name in cluster.pods:
        response = cluster.router.post(
            "/execute",
            headers={**bearer(SERVICE_TOKEN), "X-Sandbox-ID": name},
            json=RUN,
        )
        assert response.status_code == 200
        assert "ran" in response.text


def test_sandbox_token_does_not_open_another_sandbox(cluster):
    own = cluster.tokens["investigation-a"]
    pod_a, pod_b = cluster.pods["investigation-a"], cluster.pods["investigation-b"]
    assert pod_a.post("/execute", headers=bearer(own), json=RUN).status_code == 200
    for path, body in {
        "/execute": RUN,
        "/interrupt": {"thread_id": "t1"},
        "/answer": {"thread_id": "t1", "answers": {}},
        "/claim": CLAIM,
    }.items():
        assert pod_b.post(path, headers=bearer(own), json=body).status_code == 403
    assert pod_b.get("/sessions", headers=bearer(own)).status_code == 403


def test_sandbox_token_is_rejected_by_router(cluster):
    own = cluster.tokens["investigation-a"]
    for target in cluster.pods:
        response = cluster.router.post(
            "/execute", headers={**bearer(own), "X-Sandbox-ID": target}, json=RUN
        )
        assert response.status_code == 403


def test_sandbox_rejects_shared_service_token(cluster):
    response = cluster.pods["investigation-a"].post(
        "/execute", headers=bearer(SERVICE_TOKEN), json=RUN
    )
    assert response.status_code == 403


def test_sandbox_token_cannot_start_an_agent_run(monkeypatch):
    monkeypatch.setattr(sm.SandboxManager, "_load_k8s_config", lambda self: None)
    monkeypatch.delitem(sys.modules, "server", raising=False)
    server = importlib.import_module("server")
    client = TestClient(server.app, raise_server_exceptions=False)
    stolen = bearer(sandbox_token(SECRET, NS, "investigation-a"))
    for path, body in {
        "/investigate": {"prompt": "hi"},
        "/interrupt": {"thread_id": "t1"},
        "/answer": {"thread_id": "t1", "answers": {"q": "a"}},
    }.items():
        assert client.post(path, headers=stolen, json=body).status_code == 403, path


def test_tokens_are_bound_to_name_namespace_and_purpose():
    base = sandbox_token(SECRET, NS, "investigation-a")
    assert base != sandbox_token(SECRET, NS, "investigation-b")
    assert base != sandbox_token(SECRET, "other", "investigation-a")
    assert base != claim_token(SECRET, NS, "investigation-a")
    assert SECRET not in base


# --- configuration ---------------------------------------------------------


@pytest.mark.parametrize("value", ["", "too-short", SERVICE_TOKEN])
def test_unsafe_token_secret_stops_startup(monkeypatch, value):
    monkeypatch.setenv("SANDBOX_TOKEN_SECRET", value)
    with pytest.raises(SystemExit, match="SANDBOX_TOKEN_SECRET"):
        load_token_secret("x")


def test_dev_override_does_not_waive_token_secret(monkeypatch):
    monkeypatch.setenv("OPENSRE_ALLOW_UNAUTH_LOCAL_DEV", "1")  # pragma: allowlist secret
    monkeypatch.delenv("INVESTIGATE_AUTH_TOKEN")
    monkeypatch.delenv("SANDBOX_TOKEN_SECRET")
    for name in ("service_auth", "sandbox_router"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    with pytest.raises(SystemExit, match="SANDBOX_TOKEN_SECRET"):
        importlib.import_module("sandbox_router")


def test_sandbox_server_refuses_to_start_without_credential(load_sandbox):
    with pytest.raises(SystemExit, match="SANDBOX_AUTH_TOKEN"):
        load_sandbox("none")


def test_router_strips_headers_named_in_connection(router_module, monkeypatch):
    sent = []

    async def fake_send(request, stream=False):
        sent.append(request)
        return httpx.Response(200, content=b"{}", request=request)

    monkeypatch.setattr(router_module.client, "send", fake_send)
    TestClient(router_module.app).get(
        "/health",
        headers={
            **bearer(SERVICE_TOKEN),
            "X-Sandbox-ID": "investigation-a",
            "Connection": "close, X-Secret-Hop",
            "X-Secret-Hop": "1",
            "X-Kept": "1",
        },
    )
    assert "x-secret-hop" not in sent[0].headers
    assert sent[0].headers["x-kept"] == "1"


# --- manager ---------------------------------------------------------------


@pytest.fixture
def manager(monkeypatch):
    monkeypatch.setattr(sm.SandboxManager, "_load_k8s_config", lambda self: None)
    monkeypatch.setattr(sm, "generate_sandbox_jwt", lambda **_k: "jwt")
    monkeypatch.setattr(sm, "fetch_configured_integrations", lambda *_a: "[]")
    m = sm.SandboxManager(namespace=NS, image="img")
    m.custom_api = MagicMock()
    m.core_api = MagicMock()
    return m


def reply(status, body=None):
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(body or {}).encode()
    return response


def test_created_sandbox_has_only_its_own_credential(manager):
    manager.create_sandbox("t1", team_token="team")
    body = manager.custom_api.create_namespaced_custom_object.call_args.kwargs["body"]
    pod = body["spec"]["podTemplate"]["spec"]
    agent = pod["containers"][0]
    env = {e["name"]: e.get("value") for e in agent["env"]}

    assert agent["command"] == ["python", "sandbox_server.py"]
    assert env["SANDBOX_AUTH_TOKEN"] == sandbox_token(SECRET, NS, "investigation-t1")
    assert "INVESTIGATE_AUTH_TOKEN" not in env
    assert "SANDBOX_TOKEN_SECRET" not in env
    everything = json.dumps(body) + str(manager.core_api.create_namespaced_config_map.call_args)
    assert SERVICE_TOKEN not in everything
    assert SECRET not in everything


def ready_pod(manager):
    condition = types.SimpleNamespace(type="Ready", status="True")  # pragma: allowlist secret
    status = types.SimpleNamespace(phase="Running", conditions=[condition])
    pods = types.SimpleNamespace(items=[types.SimpleNamespace(status=status)])
    manager.core_api.list_namespaced_pod.return_value = pods


@pytest.mark.parametrize("status", [401, 403])
def test_wait_for_ready_fails_fast_on_auth_error(manager, monkeypatch, status):
    ready_pod(manager)
    get = MagicMock(return_value=reply(status, {"detail": "Invalid service token"}))
    monkeypatch.setattr(sm.requests, "get", get)
    with pytest.raises(sm.SandboxAuthError, match="Invalid service token"):
        manager.wait_for_ready("t1")
    assert get.call_count == 1


def test_wait_for_ready_still_retries_other_errors(manager, monkeypatch):
    ready_pod(manager)
    get = MagicMock(side_effect=[reply(502), requests.ConnectionError(), reply(200)])
    monkeypatch.setattr(sm.requests, "get", get)
    assert manager.wait_for_ready("t1") is True  # pragma: allowlist secret


def test_execute_reports_auth_error_clearly(manager, monkeypatch):
    monkeypatch.setattr(sm.requests, "post", MagicMock(return_value=reply(403)))
    info = sm.SandboxInfo(  # pragma: allowlist secret
        name="investigation-t1", thread_id="t1", created_at=None
    )  # pragma: allowlist secret
    with pytest.raises(sm.SandboxAuthError, match="SANDBOX_TOKEN_SECRET"):
        manager.execute_in_sandbox(info, "hi")  # pragma: allowlist secret
    with pytest.raises(sm.SandboxInterruptError, match="SANDBOX_TOKEN_SECRET"):
        manager.interrupt_sandbox(info)  # pragma: allowlist secret


# --- warm pool -------------------------------------------------------------


def bind(manager, pod_name="pool-x7k2p"):
    manager.custom_api.get_namespaced_custom_object.return_value = {
        "metadata": {"annotations": {"agents.x-k8s.io/pod-name": pod_name}}
    }


def inject(manager):
    return manager.inject_jwt("claim-t1", "jwt", "t1", "org", "team")


def test_claim_goes_through_router_with_pod_bound_token(manager, monkeypatch):
    bind(manager)
    post = MagicMock(return_value=reply(200))
    monkeypatch.setattr(sm.requests, "post", post)
    assert inject(manager) is True  # pragma: allowlist secret
    assert post.call_args.args == ("http://router/claim",)
    headers = post.call_args.kwargs["headers"]
    assert headers["X-Sandbox-ID"] == "claim-t1"
    assert headers["X-Sandbox-Claim-Token"] == claim_token(SECRET, NS, "pool-x7k2p")
    manager.core_api.read_namespaced_pod.assert_not_called()


def test_router_errors_are_logged_without_pod_ip_fallback(manager, monkeypatch, capsys):
    bind(manager)
    post = MagicMock(return_value=reply(502))
    monkeypatch.setattr(sm.requests, "post", post)
    assert inject(manager) is False
    assert {c.args[0] for c in post.call_args_list} == {"http://router/claim"}
    assert "502" in capsys.readouterr().out


def test_direct_claim_is_opt_in_and_never_sends_service_token(manager, monkeypatch):
    bind(manager)
    monkeypatch.setenv("SANDBOX_CLAIM_DIRECT", "true")  # pragma: allowlist secret
    manager.core_api.read_namespaced_pod.return_value.status.pod_ip = "10.0.0.9"
    post = MagicMock(return_value=reply(200))
    monkeypatch.setattr(sm.requests, "post", post)
    assert inject(manager) is True  # pragma: allowlist secret
    assert post.call_args.args == ("http://10.0.0.9:8888/claim",)
    headers = post.call_args.kwargs["headers"]
    assert headers["Authorization"] == "Bearer " + sandbox_token(SECRET, NS, "claim-t1")
    manager.core_api.read_namespaced_pod.assert_called_with(name="pool-x7k2p", namespace=NS)


def test_pool_auth_error_is_raised_not_hidden_by_fallback(manager, monkeypatch):
    bind(manager)
    monkeypatch.setattr(manager, "wait_for_claim_bound", lambda _c: "claim-t1")
    monkeypatch.setattr(sm.requests, "post", MagicMock(return_value=reply(403)))
    create = MagicMock()
    monkeypatch.setattr(manager, "create_sandbox", create)
    with pytest.raises(sm.SandboxAuthError):
        manager.create_sandbox_from_pool("t1")
    create.assert_not_called()
    manager.custom_api.delete_namespaced_custom_object.assert_called_once()


def test_claim_survives_kubernetes_api_errors(manager, monkeypatch):
    manager.custom_api.get_namespaced_custom_object.side_effect = ApiException(500)
    assert inject(manager) is False


@pytest.fixture
def warm_pod(load_sandbox, tmp_path, monkeypatch):
    """A warm pod whose claim token was written by the real init command."""
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    token_file = tmp_path / "claim-token"
    subprocess.run(
        [sys.executable, "sandbox_tokens.py", str(token_file)],
        cwd=ROOT,
        check=True,  # pragma: allowlist secret
        env={
            "SANDBOX_TOKEN_SECRET": SECRET,
            "POD_NAMESPACE": NS,
            "POD_NAME": "pool-x7k2p",
        },
    )
    module = load_sandbox("warm", claim_file=token_file)
    jwt = Path("/tmp/sandbox-jwt")
    jwt.unlink(missing_ok=True)  # pragma: allowlist secret
    for name in (
        "THREAD_ID",
        "OPENSRE_TENANT_ID",
        "OPENSRE_TEAM_ID",
        "SANDBOX_JWT",
        "GH_TOKEN",
    ):
        monkeypatch.setenv(name, "unclaimed")
    yield TestClient(module.app)
    jwt.unlink(missing_ok=True)  # pragma: allowlist secret


def claim_headers(pod, token):
    return {**bearer(token), "X-Sandbox-Claim-Token": claim_token(SECRET, NS, pod)}


def test_warm_pod_lifecycle(warm_pod):
    token = sandbox_token(SECRET, NS, "claim-t1")
    run = {"headers": bearer(token), "json": RUN}

    assert warm_pod.post("/execute", **run).status_code == 403
    assert warm_pod.post("/claim", headers=bearer(token), json=CLAIM).status_code == 401

    neighbour = claim_headers("pool-other", token)
    assert warm_pod.post("/claim", headers=neighbour, json=CLAIM).status_code == 403

    own = claim_headers("pool-x7k2p", token)
    assert warm_pod.post("/claim", headers=own, json=CLAIM).status_code == 200
    assert warm_pod.post("/execute", **run).status_code == 200

    # The claim token is spent: it cannot swap in another credential.
    hijack = claim_headers("pool-x7k2p", "attacker")
    assert warm_pod.post("/claim", headers=hijack, json=CLAIM).status_code == 403
    assert warm_pod.post("/claim", headers=own, json=CLAIM).status_code == 409


@pytest.mark.parametrize(
    "path", sorted((ROOT / "k8s").glob("sandbox-template-warmpool*.yaml")), ids=str
)
def test_warm_pool_template_wiring(path):
    template = yaml.safe_load(path.read_text())
    pod = template["spec"]["podTemplate"]
    # agent-sandbox v0.1.0 labels pool pods from the SandboxTemplate metadata and
    # pods created on demand from podTemplate, so both need the policy label.
    for labels in (template["metadata"]["labels"], pod["metadata"]["labels"]):
        assert labels["opensre.in/isolation"] == "sandbox"

    agent = next(c for c in pod["spec"]["containers"] if c["name"] == "agent")
    (init,) = pod["spec"]["initContainers"]
    assert agent["command"] == ["python", "sandbox_server.py"]
    assert "SANDBOX_CLAIM_TOKEN_FILE" in {e["name"] for e in agent["env"]}
    assert "SANDBOX_TOKEN_SECRET" in {e["name"] for e in init["env"]}
    for container in pod["spec"]["containers"]:
        names = {e["name"] for e in container.get("env", [])}
        assert not names & {"SANDBOX_TOKEN_SECRET", "INVESTIGATE_AUTH_TOKEN"}
        assert "envFrom" not in container
