"""No secret of the server is ever in a process the agent's shell can inspect."""

import asyncio
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
import runtime_secrets
import server_simple
import session_api
import session_scope
import simple_mode_auth as sma
import yaml
from fastapi.testclient import TestClient
from session_scope import SessionScope, close_session, open_session

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parent
SCRIPTS = ROOT / ".claude/skills/infrastructure-kubernetes/scripts"
linux_only = pytest.mark.skipif(sys.platform != "linux", reason="needs /proc")


@pytest.fixture
def scope():
    session = open_session(SessionScope("org-a", "team-a", "thread-1", "tok-of-a"))
    yield session
    close_session(session)


@pytest.fixture
def own_host():
    return TestClient(server_simple.app, client=("127.0.0.1", 5000))


def _auth(scope):
    return {"Authorization": f"Bearer {scope.session_token}"}


# --- /proc -------------------------------------------------------------------


@linux_only
def test_wrapper_never_exposes_server_secrets_in_proc(monkeypatch, scope):
    monkeypatch.setenv("NEO4J_PASSWORD", "sentinel-platform")  # pragma: allowlist secret
    monkeypatch.setenv("DATADOG_API_KEY", "sentinel-integration")
    monkeypatch.setenv("SOME_LIBRARY_SETTING", "sentinel-unknown")
    # As the SDK merges them to start the CLI.
    env = {**os.environ, **scope.cli_env(), "OPENSRE_CLAUDE_CLI": "/bin/true"}  # pragma: allowlist secret
    seen = 0
    for _ in range(20):
        proc = subprocess.Popen([sys.executable, "-I", str(ROOT / "agent_cli.py")], env=env)
        try:
            while proc.poll() is None:
                try:
                    data = Path(f"/proc/{proc.pid}/environ").read_bytes()
                    cmd = Path(f"/proc/{proc.pid}/cmdline").read_bytes()
                except OSError:
                    continue
                if b"agent_cli" in cmd and data:
                    seen += 1
                    assert b"sentinel" not in data
                time.sleep(0.001)
        finally:
            proc.wait()
    assert seen


def test_every_platform_secret_leaves_the_servers_environment(monkeypatch):
    monkeypatch.setattr(runtime_secrets, "_sealed", {})
    monkeypatch.setattr(runtime_secrets.sys, "platform", "test")
    for name in runtime_secrets.PLATFORM_SECRETS:
        monkeypatch.setenv(name, f"value-of-{name}")
    runtime_secrets.seal_platform_secrets()
    assert not runtime_secrets.PLATFORM_SECRETS & set(os.environ)
    for name in runtime_secrets.PLATFORM_SECRETS:
        assert runtime_secrets.get_secret(name) == f"value-of-{name}"
    assert "value-of" not in runtime_secrets.redact_text("x value-of-NEO4J_PASSWORD")  # pragma: allowlist secret


def test_the_sdk_does_not_start_the_cli_outside_a_session():
    assert os.environ["CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK"]
    import claude_agent_sdk

    sdk = Path(claude_agent_sdk.__file__).parent / "_internal/transport/subprocess_cli.py"
    assert "CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK" in sdk.read_text()


def test_health_check_program_is_unreadable_for_the_agent_user():
    compose = yaml.safe_load((REPO / "docker-compose.yml").read_text())
    command = compose["services"]["sre-agent"]["healthcheck"]["test"]
    # No shell and no curlrc: both would read files the agent's shell can write.
    assert command[:3] == ["CMD", "/opt/opensre/healthcheck", "-q"]
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert "install -o root -g root -m 0711 /usr/bin/curl /opt/opensre/healthcheck" in dockerfile
    assert dockerfile.index("/opt/opensre/healthcheck") < dockerfile.index("USER agent")


@pytest.mark.parametrize(
    "name,value",
    [
        ("MYSQL_PWD", "hunter2"),
        ("ES_PASS", "hunter2"),
        ("AZURE_STORAGE_CONNECTION_STRING", "hunter2"),
        ("AZURE_STORAGE_ENDPOINTS", "Protocol=https;AccountKey=hunter2"),
        ("GITLAB_URL", "https://hunter2@gitlab.example.com"),
        ("ELASTICSEARCH_URL", "http://a.example.com,http://u:hunter2@b.example.com"),
    ],
)
def test_less_obvious_credentials_are_withheld(monkeypatch, scope, name, value):
    monkeypatch.setenv(name, value)
    assert scope.cli_env()[name] == ""
    assert name not in session_scope.inherited_env_names()


# --- remote clusters ---------------------------------------------------------


def test_gateway_skill_works_with_the_session_environment():
    env = {"PATH": os.environ["PATH"], "K8S_GATEWAY_URL": "http://127.0.0.1:9",
           "OPENSRE_SESSION_URL": "http://127.0.0.1:9", "OPENSRE_SESSION_TOKEN": "t",
           "OPENSRE_TENANT_ID": "o", "OPENSRE_TEAM_ID": "t"}
    out = subprocess.run([sys.executable, "list_pods.py", "-n", "default", "--cluster-id", "c"],  # pragma: allowlist secret
                         cwd=SCRIPTS, env=env, capture_output=True, text=True)  # pragma: allowlist secret
    assert "INTERNAL_SERVICE_SECRET" not in out.stdout + out.stderr
    assert "agent server request failed" in out.stdout + out.stderr


class _Upstream:
    """config-service (one cluster per org) and the k8s-gateway."""

    def __init__(self):
        self.gateway_calls = []

    def install(self, monkeypatch):
        real = session_api.httpx.AsyncClient
        transport = session_api.httpx.MockTransport(self.handle)
        monkeypatch.setattr(
            session_api.httpx, "AsyncClient", lambda **kw: real(transport=transport, **kw)
        )
        monkeypatch.setenv("CONFIG_SERVICE_URL", "http://config:8080")
        monkeypatch.setenv("K8S_GATEWAY_URL", "http://gateway:8085")
        monkeypatch.setenv("INTERNAL_SERVICE_SECRET", "shared-secret-0123456789")

    def handle(self, request):
        import json

        if request.url.host == "config":
            assert "x-internal-service" not in request.headers
            owned = {"Bearer tok-of-a": "cluster-a"}[request.headers["authorization"]]
            found = request.url.path == f"/api/v1/team/k8s-clusters/{owned}"
            return session_api.httpx.Response(200 if found else 404, json={})
        self.gateway_calls.append((request.headers, json.loads(request.content)))
        return session_api.httpx.Response(200, json={"ok": True, "result": {"pods": []}})  # pragma: allowlist secret


def test_gateway_commands_run_only_on_the_orgs_clusters(monkeypatch, scope, own_host):
    upstream = _Upstream()
    upstream.install(monkeypatch)
    body = {"cluster_id": "cluster-a", "command": "list_pods", "params": {"namespace": "x"}}
    url = "/session/k8s-gateway/execute"
    r = own_host.post(url, headers=_auth(scope), json={**body, "org_id": "org-b"})
    assert r.json() == {"success": True, "result": {"pods": []}}  # pragma: allowlist secret
    [(headers, sent)] = upstream.gateway_calls
    assert headers["x-internal-service"] == "shared-secret-0123456789"
    assert (sent["org_id"], sent["cluster_id"]) == ("org-a", "cluster-a")

    for cluster, status in (("cluster-b", 404), ("../x", 422)):
        refused = own_host.post(url, headers=_auth(scope), json={**body, "cluster_id": cluster})
        assert refused.status_code == status
    assert own_host.post(url, json=body).status_code == 401
    assert len(upstream.gateway_calls) == 1


def test_gateway_errors_are_clear(monkeypatch, scope, own_host):
    upstream = _Upstream()
    upstream.install(monkeypatch)
    body = {"cluster_id": "cluster-a", "command": "list_pods"}
    url = "/session/k8s-gateway/execute"
    monkeypatch.delenv("INTERNAL_SERVICE_SECRET")
    r = own_host.post(url, headers=_auth(scope), json=body)
    assert r.status_code == 503 and "INTERNAL_SERVICE_SECRET" in r.json()["detail"]
    monkeypatch.delenv("K8S_GATEWAY_URL")
    r = own_host.post(url, headers=_auth(scope), json=body)
    assert r.status_code == 503 and "K8S_GATEWAY_URL" in r.json()["detail"]


# --- sign-in -----------------------------------------------------------------


def test_bad_tokens_do_not_lock_out_a_valid_one(monkeypatch):
    monkeypatch.setattr(sma, "_failed_logins", sma.FailedLoginLimiter(3, 60))
    monkeypatch.setattr(
        sma,
        "_auth_me",
        lambda token, url: (
            ({"org_id": "o", "team_node_id": "t"}, 200) if token == "never-seen" else (None, 401)
        ),
    )
    client = TestClient(server_simple.app)

    def status(token):
        return client.get("/", headers={"Authorization": f"Bearer {token}"}).status_code

    assert [status(f"bad-{i}") for i in range(5)] == [401, 401, 401, 429, 429]
    assert status("never-seen") == 200


def test_non_ascii_token_is_401_without_a_lookup(monkeypatch):
    def lookup(*_):
        raise AssertionError("not reached")

    monkeypatch.setattr(sma, "_auth_me", lookup)
    headers = [(b"authorization", "Bearer t\xf6ken".encode("latin-1"))]
    assert TestClient(server_simple.app).get("/", headers=headers).status_code == 401


# --- one team per deployment -------------------------------------------------


def test_a_second_team_is_logged_once(monkeypatch, caplog):
    monkeypatch.setattr(server_simple, "_teams_served", set())
    server_simple._warn_about_another_team("o", "t1")
    server_simple._warn_about_another_team("o", "t1")
    assert not caplog.records
    server_simple._warn_about_another_team("o", "t2")
    server_simple._warn_about_another_team("o", "t2")
    [record] = caplog.records
    assert "o/t2" in record.getMessage()


def test_single_team_mode_refuses_other_teams(monkeypatch):
    monkeypatch.setattr(server_simple, "_SINGLE_TEAM", True)  # pragma: allowlist secret
    monkeypatch.setattr(server_simple, "_ORG_ID", "o")
    monkeypatch.setattr(server_simple, "_TEAM_NODE_ID", "t1")
    monkeypatch.setattr(
        sma, "_auth_me", lambda token, url: ({"org_id": "o", "team_node_id": token}, 200)
    )
    client = TestClient(server_simple.app)
    own = client.get("/", headers={"Authorization": "Bearer t1"})
    assert own.status_code == 200 and own.json()["single_team"] is True  # pragma: allowlist secret
    assert client.get("/", headers={"Authorization": "Bearer t2"}).status_code == 403
    assert client.get("/health").status_code == 200


# --- end of a session --------------------------------------------------------


class _Session:
    is_running = False
    _was_interrupted = False
    client = object()

    def __init__(self, session_id):
        self.session_id = session_id
        self.stopped = False

    async def cleanup(self):
        self.stopped = True  # pragma: allowlist secret

    async def execute(self, prompt, images=None):
        if False:
            yield


def test_an_idle_session_ends_and_the_next_message_resumes_it(monkeypatch):
    monkeypatch.setenv("AGENT_SESSION_IDLE_SECONDS", "0.2")
    started, tokens = [], []

    async def start(thread_id, team_config, resume):
        tokens.append(server_simple._scope_by_thread[thread_id].session_token)
        started.append((_Session(f"sdk-{len(started)}"), resume))
        return started[-1][0]

    monkeypatch.setattr(server_simple, "_start_interactive_session", start)
    monkeypatch.setattr(server_simple, "finalize_investigation", lambda **k: None)
    monkeypatch.setattr(server_simple, "_create_agent_run", lambda *a, **k: None)
    thread = "thread-idle"

    async def turn(messages, responses):
        await messages.put({"prompt": "hi"})
        while await asyncio.wait_for(responses.get(), 5) is not None:
            pass

    async def run():
        messages = server_simple._message_queues[thread] = asyncio.Queue()
        responses = server_simple._response_queues[thread] = asyncio.Queue()
        task = asyncio.create_task(server_simple.agent_background_task(thread))
        await turn(messages, responses)
        assert session_scope.find_session(tokens[0])
        await turn(messages, responses)
        assert len(started) == 1
        for _ in range(100):
            if started[0][0].stopped:
                break
            await asyncio.sleep(0.05)
        assert session_scope.find_session(tokens[0]) is None
        assert thread not in server_simple._active_sessions
        await turn(messages, responses)
        await messages.put(None)
        await asyncio.wait_for(task, 10)

    asyncio.run(run())
    assert [resume for _, resume in started] == [None, "sdk-0"]
    assert tokens[0] != tokens[1]
    assert all(session.stopped for session, _ in started)
    assert session_scope.find_session(tokens[1]) is None


@linux_only
def test_processes_left_by_a_session_are_killed(scope):
    env = {"PATH": os.environ["PATH"], "OPENSRE_SESSION_TOKEN": scope.session_token}
    left = subprocess.Popen(["sleep", "60"], env=env, start_new_session=True)  # pragma: allowlist secret
    other = subprocess.Popen(["sleep", "60"], env={**env, "OPENSRE_SESSION_TOKEN": "other"})
    try:
        time.sleep(0.2)
        session_scope.kill_session_processes(scope.session_token)
        assert not Path(f"/proc/{left.pid}").exists()
        assert other.poll() is None
    finally:
        other.kill()
        other.wait()
        if left.poll() is None:
            os.kill(left.pid, signal.SIGKILL)


@pytest.mark.parametrize("value", ["abc", "-5", "", "nan"])
def test_a_bad_timeout_does_not_break_a_turn(monkeypatch, value):
    monkeypatch.setenv("AGENT_TIMEOUT_SECONDS", value)
    assert runtime_secrets.positive_number("AGENT_TIMEOUT_SECONDS", 600) == 600
    monkeypatch.setenv("AGENT_TURN_TIMEOUT_GRACE_SECONDS", "0")
    assert (
        runtime_secrets.positive_number("AGENT_TURN_TIMEOUT_GRACE_SECONDS", 30, zero_ok=True) == 0  # pragma: allowlist secret
    )
