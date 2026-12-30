"""Auth, thread tenancy and rate limiting for server_simple."""

from unittest.mock import MagicMock, patch

import pytest
import simple_mode_auth as sma
import server_simple
from fastapi.testclient import TestClient


@pytest.fixture
def client():
    return TestClient(server_simple.app)


def test_health_unauthenticated_ok(client):
    assert client.get("/health").status_code == 200


def test_memory_stats_without_token_returns_401(client, monkeypatch):
    monkeypatch.setenv("INVESTIGATE_AUTH_TOKEN", "configured-token")
    assert client.get("/memory/stats").status_code == 401


def test_protected_route_503_when_investigate_token_unset(client, monkeypatch):
    monkeypatch.setenv("INVESTIGATE_AUTH_TOKEN", "")
    assert client.get("/").status_code == 503


def test_service_token_allows_root(client, service_auth_headers):
    assert client.get("/", headers=service_auth_headers).status_code == 200


def test_invalid_token_returns_401(client, monkeypatch):
    monkeypatch.setattr(sma, "_auth_me", lambda _t, _u: (None, 401))
    resp = client.get("/memory/stats", headers={"Authorization": "Bearer bad-token"})
    assert resp.status_code == 401


def test_team_token_scoped_memory(client, monkeypatch):
    monkeypatch.setattr(
        sma,
        "_auth_me",
        lambda _t, _u: ({"org_id": "org-a", "team_node_id": "team-a"}, 200),
    )

    captured = {}

    def fake_tenancy(request):
        ctx = server_simple._caller_auth(request)
        captured["org"] = ctx.org_id
        captured["team"] = ctx.team_node_id
        return ctx.org_id, ctx.team_node_id

    class FakeResult:
        def single(self):
            return {"total": 0, "resolved": 0, "issue_types": []}

    class FakeSession:
        def run(self, q, **params):
            captured["cypher"] = params
            return FakeResult()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    monkeypatch.setattr(server_simple, "_tenancy_from_request", fake_tenancy)
    monkeypatch.setattr(
        server_simple,
        "get_driver",
        lambda: MagicMock(session=lambda **kw: FakeSession()),
    )

    resp = client.get(
        "/memory/stats",
        headers={"Authorization": "Bearer team-a-token"},
    )
    assert resp.status_code == 200
    assert captured["org"] == "org-a"
    assert captured["team"] == "team-a"


def test_cross_team_thread_queue_message_forbidden(client, service_auth_headers):
    server_simple._team_identity_by_thread["thread-other"] = ("pilot", "OTHER")
    other_session = MagicMock()
    other_session.is_running = 1
    server_simple._active_sessions["thread-other"] = other_session

    resp = client.post(
        "/threads/thread-other/queue-message",
        json={"text": "hi"},
        headers=service_auth_headers,
    )
    assert resp.status_code == 403


def test_same_team_thread_queue_message_ok(client, service_auth_headers, monkeypatch):
    server_simple._team_identity_by_thread["thread-mine"] = (
        server_simple._ORG_ID,
        server_simple._TEAM_NODE_ID,
    )
    session = MagicMock()
    session.is_running = 1
    session.enqueue_message = MagicMock(return_value=1)
    server_simple._active_sessions["thread-mine"] = session
    import asyncio

    server_simple._response_queues["thread-mine"] = asyncio.Queue()

    resp = client.post(
        "/threads/thread-mine/queue-message",
        json={"text": "check redis"},
        headers=service_auth_headers,
    )
    assert resp.status_code == 200


def test_investigate_without_token_returns_401_no_run_created(client, monkeypatch):
    monkeypatch.setenv("INVESTIGATE_AUTH_TOKEN", "configured-token")
    created = []
    monkeypatch.setattr(
        server_simple, "_create_agent_run", lambda *a, **k: created.append(1) or "r"
    )
    resp = client.post("/investigate", json={"prompt": "hello"})
    assert resp.status_code == 401
    assert not created


def test_investigate_rate_limit_returns_429(client, service_auth_headers, monkeypatch):
    server_simple._investigate_rate_limiter = sma.SlidingWindowRateLimiter(1, 60)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")

    async def fake_bg(thread_id, resume_session_id=None):
        pass

    monkeypatch.setattr(server_simple, "agent_background_task", fake_bg)
    monkeypatch.setattr(server_simple, "_background_tasks", {})
    monkeypatch.setattr(server_simple, "_message_queues", {})
    monkeypatch.setattr(server_simple, "_response_queues", {})
    monkeypatch.setattr(server_simple, "_team_identity_by_thread", {})

    with patch.object(server_simple, "create_investigation_stream", return_value=iter([])):
        body = {"prompt": "test"}
        assert client.post("/investigate", json=body, headers=service_auth_headers).status_code == 200
        assert client.post("/investigate", json=body, headers=service_auth_headers).status_code == 429