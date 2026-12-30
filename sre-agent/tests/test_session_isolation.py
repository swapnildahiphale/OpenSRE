"""What a simple-mode session can see: environment, workspace, session API."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import runtime_secrets
import server_simple
import session_api
import session_scope
from fastapi.testclient import TestClient
from session_scope import SessionScope, close_session, open_session, workspace_path

SKILLS = Path(__file__).resolve().parent.parent / ".claude" / "skills"


def _child_env(scope: SessionScope) -> dict:
    """The environment behind the real wrapper, as the SDK would start it."""
    env = {**os.environ, **scope.cli_env(), "OPENSRE_CLAUDE_CLI": "/usr/bin/env"}
    out = subprocess.run(
        [sys.executable, "-I", str(session_scope._REPO_CLI_WRAPPER)],
        env=env,
        capture_output=True,  # pragma: allowlist secret
        text=True,  # pragma: allowlist secret
        check=True,  # pragma: allowlist secret
    ).stdout
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


@pytest.fixture
def scope():
    session = open_session(SessionScope("org-a", "team-a", "thread-1", "tok-of-a"))
    yield session
    close_session(session)


@pytest.fixture
def local_client():  # pragma: allowlist secret
    return TestClient(server_simple.app, client=("127.0.0.1", 5000))


def _auth(scope):
    return {"Authorization": f"Bearer {scope.session_token}"}


def test_child_gets_no_platform_secret(monkeypatch, scope):
    for name in runtime_secrets.PLATFORM_SECRETS:
        monkeypatch.setenv(name, f"value-of-{name}")
    monkeypatch.setenv("AGENT_CHILD_ENV_ALLOW", "NEO4J_PASSWORD,POSTGRES_PASSWORD")  # pragma: allowlist secret
    env = _child_env(scope)
    assert "value-of-" not in json.dumps(env)
    assert "tok-of-a" not in json.dumps(env)
    assert env["ANTHROPIC_API_KEY"] == scope.session_token


def test_child_gets_the_verified_team_not_the_servers(monkeypatch, scope):
    monkeypatch.setenv("OPENSRE_TENANT_ID", "server-org")
    monkeypatch.setenv("OPENSRE_TEAM_ID", "server-team")
    env = _child_env(scope)
    assert (env["OPENSRE_TENANT_ID"], env["OPENSRE_TEAM_ID"]) == ("org-a", "team-a")
    assert (env["TENANT_ID"], env["TEAM_ID"]) == ("org-a", "team-a")


def test_every_credential_a_skill_reads_is_withheld_unless_listed(monkeypatch, scope):
    names = set()
    for script in SKILLS.rglob("*.py"):
        names |= set(re.findall(r"""["']([A-Z][A-Z0-9]*_[A-Z0-9_]+)["']""", script.read_text()))
    credentials = {
        n for n in names if re.search(r"SECRET|TOKEN|PASSWORD|_KEY$|_JWT$", n)
    } - {"OPENSRE_SESSION_TOKEN", "FLAGD_KEY"}
    assert {"DATADOG_API_KEY", "GRAFANA_PASSWORD", "GITLAB_TOKEN"} <= credentials
    for name in credentials:
        monkeypatch.setenv(name, "a-credential")
    assert "a-credential" not in _child_env(scope).values()

    monkeypatch.setenv("AGENT_CHILD_ENV_ALLOW", " DATADOG_API_KEY ,, ")
    env = _child_env(scope)
    assert [n for n, v in env.items() if v == "a-credential"] == ["DATADOG_API_KEY"]


def test_settings_pass_but_urls_with_a_password_do_not(monkeypatch, scope):
    monkeypatch.setenv("GRAFANA_URL", "https://grafana.example.com")
    monkeypatch.setenv("LOKI_URL", "https://user:pw@loki.example.com")  # pragma: allowlist secret
    # Base64 credentials may start with "/", like a path to a mounted file.
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "/not/a/file")
    monkeypatch.setenv("GOOGLE_SERVICE_ACCOUNT_KEY", __file__)
    env = _child_env(scope)
    assert env["GRAFANA_URL"] == "https://grafana.example.com"
    assert env["GOOGLE_SERVICE_ACCOUNT_KEY"] == __file__
    assert "LOKI_URL" not in env
    assert "AWS_SECRET_ACCESS_KEY" not in env


def test_teams_never_share_a_directory():
    paths = {
        workspace_path("a", "b", "t"),
        workspace_path("a", "c", "t"),
        workspace_path("b", "b", "t"),
        workspace_path('a", "b', "", "t"),
        workspace_path("..", "/", "t"),
    }
    assert len(paths) == 5
    assert all(p.parent.parent == session_scope.SESSIONS_ROOT for p in paths)
    for bad in ("", ".", "..", "a/b", "a/", "a%2F", "a\n", "x" * 129, "é"):
        with pytest.raises(ValueError):
            workspace_path("a", "b", bad)


def test_transcripts_are_kept_per_team(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    a = SessionScope("org-a", "team", "t").claude_config_dir
    b = SessionScope("org-b", "team", "t").claude_config_dir
    assert a != b
    assert a.parent == b.parent == tmp_path / "teams"


def test_session_token_works_only_locally_and_only_while_open(scope, local_client):  # pragma: allowlist secret
    remote = TestClient(server_simple.app, client=("10.0.0.9", 5000))
    body = {"service": "checkout"}
    assert remote.post("/session/graph/x", headers=_auth(scope), json=body).status_code == 403
    assert local_client.post("/session/graph/x", json=body).status_code == 401  # pragma: allowlist secret
    assert (
        local_client.post("/session/graph/x", headers=_auth(scope), json=body).status_code  # pragma: allowlist secret
        == 404
    )
    close_session(scope)
    assert (
        local_client.post("/session/graph/x", headers=_auth(scope), json=body).status_code  # pragma: allowlist secret
        == 401
    )


def test_session_token_is_no_login_for_the_public_api(scope, local_client, monkeypatch):  # pragma: allowlist secret
    monkeypatch.setattr("simple_mode_auth._auth_me", lambda *a: (None, 401))
    resp = local_client.get("/memory/episodes", headers=_auth(scope))  # pragma: allowlist secret
    assert resp.status_code == 401


def test_memory_search_uses_the_sessions_team(scope, local_client, monkeypatch):  # pragma: allowlist secret
    seen = {}

    def search(query, **kwargs):
        seen.update(kwargs)
        return {"episodes": []}

    monkeypatch.setattr("memory.search.search_memory", search)
    resp = local_client.post(  # pragma: allowlist secret
        "/session/memory/search",
        headers=_auth(scope),
        json={"query": "q", "org_id": "org-b", "team_node_id": "team-b"},
    )
    assert resp.status_code == 200
    assert (seen["org_id"], seen["team_node_id"]) == ("org-a", "team-a")


def test_llm_proxy_swaps_the_token_and_limits_paths(scope, local_client, monkeypatch):  # pragma: allowlist secret
    import httpx

    seen = []

    async def reply():
        yield b'{"ok": true}'  # pragma: allowlist secret

    def upstream(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=reply())

    monkeypatch.setenv("ANTHROPIC_API_KEY", "real-key")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://llm.example.com/")
    monkeypatch.setattr(
        session_api,
        "_llm_client",
        httpx.AsyncClient(transport=httpx.MockTransport(upstream)),
    )
    headers = {"X-Api-Key": scope.session_token, "anthropic-version": "2023-06-01"}
    ok = local_client.post("/session/llm/v1/messages?beta=true", headers=headers, json={})  # pragma: allowlist secret
    assert ok.status_code == 200
    assert str(seen[0].url) == "https://llm.example.com/v1/messages?beta=true"  # pragma: allowlist secret
    assert seen[0].headers["x-api-key"] == "real-key"
    assert seen[0].headers["anthropic-version"] == "2023-06-01"
    assert scope.session_token not in str(seen[0].headers)

    for path in ("v1/files", "v1/organizations/api_keys", "v1/messages/batches"):
        assert (
            local_client.get(f"/session/llm/{path}", headers=headers).status_code == 404  # pragma: allowlist secret
        )
    assert len(seen) == 1


def test_the_startup_hint_names_only_credentials_that_can_be_listed(monkeypatch, caplog):
    monkeypatch.setenv("DATADOG_API_KEY", "x")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    session_scope.log_withheld_credentials()
    assert "DATADOG_API_KEY" in caplog.text
    assert "ANTHROPIC_API_KEY" not in caplog.text
