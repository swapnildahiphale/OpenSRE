"""Per-sandbox credentials: isolation, warm-pool claims, manifests, fail-fast."""

import asyncio
import importlib
import importlib.util
import json
import subprocess
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest
import requests
import sandbox_manager as sm
import yaml
from fastapi.testclient import TestClient
from kubernetes.client.rest import ApiException
from sandbox_tokens import (
    claim_token,
    load_token_secret,
    sandbox_token,
    verify_gateway_token,
)

ROOT = Path(__file__).resolve().parents[1]
NS = "ns-test"
DEV_OVERRIDE = "OPENSRE_ALLOW_UNAUTH_LOCAL_DEV"  # pragma: allowlist secret
SERVICE_TOKEN = "unit-service-token-0123456789abcdef0123"
SECRET = "unit-token-secret-0123456789abcdef0123456789"
RUN = {"prompt": "hi", "thread_id": "t1"}
CLAIM = {"jwt_token": "jwt", "thread_id": "t", "tenant_id": "o", "team_id": "m"}


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def target(name):
    return {"X-Sandbox-ID": name, "X-Sandbox-UID": f"uid-{name}"}


@pytest.fixture(autouse=1)
def env(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "sandbox-router"))
    monkeypatch.setenv("INVESTIGATE_AUTH_TOKEN", SERVICE_TOKEN)
    monkeypatch.setenv("SANDBOX_TOKEN_SECRET", SECRET)
    monkeypatch.setenv("SANDBOX_NAMESPACE", NS)
    monkeypatch.setenv("SANDBOX_ROUTER_BASE_URL", "http://router")
    for name in (
        DEV_OVERRIDE,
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
    tokens = {n: sandbox_token(SECRET, NS, n, f"uid-{n}") for n in names}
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
            headers={**bearer(SERVICE_TOKEN), **target(name)},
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
    for name in cluster.pods:
        response = cluster.router.post(
            "/execute", headers={**bearer(own), **target(name)}, json=RUN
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
    stolen = bearer(sandbox_token(SECRET, NS, "investigation-a", "uid"))
    for path, body in {
        "/investigate": {"prompt": "hi"},
        "/interrupt": {"thread_id": "t1"},
        "/answer": {"thread_id": "t1", "answers": {"q": "a"}},
    }.items():
        assert client.post(path, headers=stolen, json=body).status_code == 403, path


def test_tokens_are_bound_to_name_namespace_uid_and_purpose():
    base = sandbox_token(SECRET, NS, "investigation-a", "uid-1")
    assert base != sandbox_token(SECRET, NS, "investigation-b", "uid-1")
    assert base != sandbox_token(SECRET, "other", "investigation-a", "uid-1")
    # A recreated sandbox of the same name gets a new credential.
    assert base != sandbox_token(SECRET, NS, "investigation-a", "uid-2")
    assert base != claim_token(SECRET, NS, "investigation-a")
    assert SECRET not in base


# --- configuration ---------------------------------------------------------


@pytest.mark.parametrize("value", ["", "too-short", SERVICE_TOKEN])
def test_unsafe_token_secret_stops_startup(monkeypatch, value):
    monkeypatch.setenv("SANDBOX_TOKEN_SECRET", value)
    with pytest.raises(SystemExit, match="SANDBOX_TOKEN_SECRET"):
        load_token_secret("x")


def test_short_service_token_stops_startup(monkeypatch):
    monkeypatch.setattr(sm.SandboxManager, "_load_k8s_config", lambda self: None)
    monkeypatch.setenv("INVESTIGATE_AUTH_TOKEN", "x" * 31)
    for name in ("sandbox_router", "server"):
        for loaded in ("service_auth", name):
            monkeypatch.delitem(sys.modules, loaded, raising=False)
        with pytest.raises(SystemExit, match="INVESTIGATE_AUTH_TOKEN must be at least 32"):
            importlib.import_module(name)


def test_dev_override_does_not_waive_token_secret(monkeypatch):
    monkeypatch.setenv(DEV_OVERRIDE, "1")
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
            **target("investigation-a"),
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
    m.custom_api.create_namespaced_custom_object.return_value = {"metadata": {"uid": "uid-1"}}
    return m


def reply(status, body=None):
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(body or {}).encode()
    return response


def created(manager):
    """Return the Sandbox and Secret bodies the manager sent to Kubernetes."""
    sandbox = manager.custom_api.create_namespaced_custom_object.call_args.kwargs["body"]
    return sandbox, manager.core_api.create_namespaced_secret.call_args.kwargs["body"]


def test_created_sandbox_has_only_its_own_credential(manager):
    manager.create_sandbox("t1", tenant_id="org-1", team_token="team-token-1")
    body, secret = created(manager)
    pod = body["spec"]["podTemplate"]["spec"]
    agent = pod["containers"][0]
    names = {e["name"] for e in agent["env"]}

    assert agent["command"] == ["python", "sandbox_server.py"]
    assert not names & {"INVESTIGATE_AUTH_TOKEN", "SANDBOX_TOKEN_SECRET", "INTERNAL_SERVICE_SECRET"}
    assert secret.string_data["SANDBOX_AUTH_TOKEN"] == sandbox_token(
        SECRET, NS, "investigation-t1", "uid-1"
    )
    everything = json.dumps(body) + str(secret)
    assert SERVICE_TOKEN not in everything
    assert SECRET not in everything


def test_credentials_are_only_in_the_sandbox_secret(manager):
    manager.create_sandbox("t1", tenant_id="org-1", team_token="team-token-1", jwt_token="jwt-1")
    body, secret = created(manager)
    env = {e["name"]: e for e in body["spec"]["podTemplate"]["spec"]["containers"][0]["env"]}

    for key in ("SANDBOX_AUTH_TOKEN", "TEAM_TOKEN", "K8S_GATEWAY_TOKEN"):
        ref = env[key]["valueFrom"]["secretKeyRef"]
        assert ref == {"name": secret.metadata.name, "key": key}
        assert secret.string_data[key] not in json.dumps(body)
    assert "jwt-1" in secret.string_data["envoy.yaml"]
    assert "jwt-1" not in json.dumps(body)
    manager.core_api.create_namespaced_config_map.assert_not_called()


def test_sandbox_secret_is_owned_by_the_sandbox(manager):
    manager.create_sandbox("t1")
    (owner,) = created(manager)[1].metadata.owner_references
    assert (owner.kind, owner.name, owner.uid) == ("Sandbox", "investigation-t1", "uid-1")


def test_same_name_never_reuses_a_secret(manager):
    names = set()
    for _ in range(2):
        manager.create_sandbox("t1")
        names.add(created(manager)[1].metadata.name)
    assert len(names) == 2


def test_sandbox_without_credentials_is_removed(manager):
    manager.core_api.create_namespaced_secret.side_effect = ApiException(403)
    with pytest.raises(Exception, match="Failed to store credentials"):
        manager.create_sandbox("t1")
    delete = manager.custom_api.delete_namespaced_custom_object
    assert delete.call_args.kwargs["name"] == "investigation-t1"


def existing_sandbox(manager, age_seconds=60):
    """Make the API return a sandbox as created by create_sandbox()."""
    manager.create_sandbox("t1")
    body, secret = created(manager)
    born = datetime.now(timezone.utc) - timedelta(seconds=age_seconds)
    metadata = {"uid": "uid-1", "creationTimestamp": born.isoformat()}
    manager.custom_api.get_namespaced_custom_object.return_value = {**body, "metadata": metadata}
    manager.core_api.create_namespaced_secret.reset_mock()
    return secret.metadata.name


@pytest.mark.parametrize("status, lacking", [(None, 1), (409, 0), (403, 0), (500, 0)])
def test_missing_credentials_are_detected_without_reading_secrets(manager, status, lacking):
    name = existing_sandbox(manager)
    probe = manager.core_api.create_namespaced_secret
    probe.side_effect = ApiException(status) if status else None
    assert manager.lacks_credentials(manager.get_sandbox("t1")) == bool(lacking)
    assert probe.call_args.kwargs["dry_run"] == "All"
    assert probe.call_args.kwargs["body"].metadata.name == name
    manager.core_api.read_namespaced_secret.assert_not_called()


def test_sandbox_still_being_created_is_left_alone(manager):
    existing_sandbox(manager, age_seconds=1)
    assert not manager.lacks_credentials(manager.get_sandbox("t1"))


def test_warm_pool_sandbox_has_no_secret_to_lack(manager):
    volumes = [{"name": "envoy-config", "configMap": {"name": "envoy-warmpool-config"}}]
    manager.custom_api.get_namespaced_custom_object.return_value = {
        "metadata": {"uid": "uid-1", "creationTimestamp": "2026-01-01T00:00:00Z"},
        "spec": {"podTemplate": {"spec": {"volumes": volumes}}},
    }
    assert not manager.lacks_credentials(manager.get_sandbox("t1"))
    manager.core_api.create_namespaced_secret.assert_not_called()


@pytest.mark.parametrize("lacking", [1, 0])
def test_follow_up_recreates_only_a_sandbox_without_credentials(monkeypatch, lacking):
    monkeypatch.setattr(sm.SandboxManager, "_load_k8s_config", lambda self: None)
    monkeypatch.delenv("USE_WARM_POOL", raising=False)
    monkeypatch.delitem(sys.modules, "server", raising=False)
    server = importlib.import_module("server")
    fake = MagicMock()
    fake.lacks_credentials.return_value = lacking
    monkeypatch.setattr(server, "sandbox_manager", fake)
    monkeypatch.setattr(server, "get_or_create_session_jwt", lambda *_a: ("jwt", 1))
    monkeypatch.setattr(server, "mint_team_token", lambda *_a: "team-token")
    asyncio.run(server._investigate_inner(server.InvestigateRequest(prompt="x", thread_id="t1")))
    assert fake.delete_sandbox.call_count == lacking
    assert fake.create_sandbox.call_count == lacking
    if lacking:
        assert fake.create_sandbox.call_args.kwargs["team_token"] == "team-token"
    assert fake.reset_sandbox_ttl.call_count == 1 - lacking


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
    assert manager.wait_for_ready("t1")


def test_execute_reports_auth_error_clearly(manager, monkeypatch):
    monkeypatch.setattr(sm.requests, "post", MagicMock(return_value=reply(403)))
    sandbox = sm.SandboxInfo(  # pragma: allowlist secret
        name="investigation-t1", thread_id="t1", created_at=None
    )
    with pytest.raises(sm.SandboxAuthError, match="SANDBOX_TOKEN_SECRET"):
        manager.execute_in_sandbox(sandbox, "hi")
    with pytest.raises(sm.SandboxInterruptError, match="SANDBOX_TOKEN_SECRET"):
        manager.interrupt_sandbox(sandbox)


# --- warm pool -------------------------------------------------------------


def bind(manager, pod_name="pool-x7k2p"):
    manager.custom_api.get_namespaced_custom_object.return_value = {
        "metadata": {
            "uid": "uid-1",
            "annotations": {"agents.x-k8s.io/pod-name": pod_name},
        }
    }


def inject(manager):
    return manager.inject_jwt("claim-t1", "jwt", "t1", "org", "team")


def test_claim_goes_through_router_with_pod_bound_token(manager, monkeypatch):
    bind(manager)
    post = MagicMock(return_value=reply(200))
    monkeypatch.setattr(sm.requests, "post", post)
    assert inject(manager)
    assert post.call_args.args == ("http://router/claim",)
    headers = post.call_args.kwargs["headers"]
    assert headers["X-Sandbox-ID"] == "claim-t1"
    assert headers["X-Sandbox-UID"] == "uid-1"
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
    monkeypatch.setenv("SANDBOX_CLAIM_DIRECT", "1")
    manager.core_api.read_namespaced_pod.return_value.status.pod_ip = "10.0.0.9"
    post = MagicMock(return_value=reply(200))
    monkeypatch.setattr(sm.requests, "post", post)
    assert inject(manager)
    assert post.call_args.args == ("http://10.0.0.9:8888/claim",)
    headers = post.call_args.kwargs["headers"]
    assert headers["Authorization"] == "Bearer " + sandbox_token(SECRET, NS, "claim-t1", "uid-1")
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


NOT_CLAIMED = {"detail": "Sandbox has not been claimed"}


def test_lost_claim_is_not_blamed_on_the_keys(manager, monkeypatch):
    bind(manager)
    monkeypatch.setattr(sm.requests, "post", MagicMock(return_value=reply(403, NOT_CLAIMED)))
    sandbox = sm.SandboxInfo(  # pragma: allowlist secret
        name="claim-t1", thread_id="t1", created_at=None
    )
    with pytest.raises(sm.SandboxNotClaimedError, match="container restarted") as error:
        manager.execute_in_sandbox(sandbox, "hi")
    assert "SANDBOX_TOKEN_SECRET" not in str(error.value)


def test_replacement_sandbox_skips_the_pool(manager, monkeypatch):
    monkeypatch.setattr(manager, "wait_for_ready", lambda _t: 1)
    sandbox = manager.replace_unclaimed_sandbox("t1", tenant_id="org-1", jwt_token="jwt")
    assert sandbox.name == "investigation-t1"
    delete = manager.custom_api.delete_namespaced_custom_object
    assert delete.call_args.kwargs["plural"] == "sandboxclaims"
    assert created(manager)[0]["kind"] == "Sandbox"


def test_stream_replaces_a_sandbox_that_lost_its_claim(monkeypatch):
    monkeypatch.setattr(sm.SandboxManager, "_load_k8s_config", lambda self: None)
    monkeypatch.delitem(sys.modules, "server", raising=False)
    server = importlib.import_module("server")
    good = MagicMock(status_code=200, headers={})
    good.iter_lines.return_value = ['data: {"type": "result"}']
    fake = MagicMock()
    fake.execute_in_sandbox.side_effect = [server.SandboxNotClaimedError("lost"), good]
    replace = MagicMock(return_value="new-sandbox")

    stream = server.create_investigation_stream(
        fake, "old-sandbox", "t1", "hi", False, replace_sandbox=replace
    )
    assert '"result"' in "".join(stream())
    replace.assert_called_once_with()
    assert [c.args[0] for c in fake.execute_in_sandbox.call_args_list] == [
        "old-sandbox",
        "new-sandbox",
    ]


def test_claim_survives_kubernetes_api_errors(manager, monkeypatch):
    manager.custom_api.get_namespaced_custom_object.side_effect = ApiException(500)
    assert inject(manager) is False


def test_claim_carries_a_gateway_token_for_the_org(manager, monkeypatch):
    bind(manager)
    post = MagicMock(return_value=reply(200))
    monkeypatch.setattr(sm.requests, "post", post)
    inject(manager)
    payload = post.call_args.kwargs["json"]
    claims = verify_gateway_token(SECRET, NS, payload["k8s_gateway_token"])
    assert (claims["org"], claims["sandbox"]) == ("org", "claim-t1")
    assert payload["k8s_gateway_url"] == "http://router/gateway"


@pytest.fixture
def warm_pod(load_sandbox, tmp_path, monkeypatch):
    """A warm pod whose claim token was written by the real init command."""
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    token_file = tmp_path / "claim-token"
    subprocess.run(
        [sys.executable, "sandbox_tokens.py", str(token_file)],
        cwd=ROOT,
        check=1,
        env={
            "SANDBOX_TOKEN_SECRET": SECRET,
            "POD_NAMESPACE": NS,
            "POD_NAME": "pool-x7k2p",
        },
    )
    module = load_sandbox("warm", claim_file=token_file)
    jwt = Path("/tmp/sandbox-jwt")
    jwt.unlink(missing_ok=1)
    for name in (
        "THREAD_ID",
        "OPENSRE_TENANT_ID",
        "OPENSRE_TEAM_ID",
        "SANDBOX_JWT",
        "GH_TOKEN",
    ):
        monkeypatch.setenv(name, "unclaimed")
    yield TestClient(module.app)
    jwt.unlink(missing_ok=1)


def claim_headers(pod, token):
    return {**bearer(token), "X-Sandbox-Claim-Token": claim_token(SECRET, NS, pod)}


def test_warm_pod_lifecycle(warm_pod):
    token = sandbox_token(SECRET, NS, "claim-t1", "uid-1")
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


def test_restarted_warm_pod_reports_the_lost_claim(warm_pod, load_sandbox, tmp_path):
    token = sandbox_token(SECRET, NS, "claim-t1", "uid-1")
    own = claim_headers("pool-x7k2p", token)
    assert warm_pod.post("/claim", headers=own, json=CLAIM).status_code == 200

    # The JWT file is on a pod volume, so it is still there after a restart.
    restarted = TestClient(load_sandbox("warm2", claim_file=tmp_path / "claim-token").app)
    response = restarted.post("/execute", headers=bearer(token), json=RUN)
    assert (response.status_code, response.json()) == (403, NOT_CLAIMED)
    # A claim whose reply was lost to the restart can be retried.
    assert restarted.post("/claim", headers=own, json=CLAIM).status_code == 200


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
