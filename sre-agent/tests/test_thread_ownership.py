"""Thread ownership, resume ownership and limits of the public API."""

import httpx
import pytest
import server_simple
import simple_mode_auth as sma
from fastapi import HTTPException
from fastapi.testclient import TestClient

real_auth_me = sma._auth_me
real_claim_thread = server_simple._claim_thread


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("INVESTIGATE_AUTH_TOKEN", "service-token-for-tests")
    monkeypatch.setenv("INTERNAL_SERVICE_SECRET", "internal-secret-for-tests")  # pragma: allowlist secret
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setattr(
        sma,
        "_auth_me",
        lambda token, url: ({"org_id": token, "team_node_id": "team"}, 200),
    )

    async def no_task(thread_id, resume_session_id=None):
        return None

    async def stream(*args, **kwargs):
        yield "data: {}\n\n"

    monkeypatch.setattr(server_simple, "_ensure_background_task", no_task)
    monkeypatch.setattr(server_simple, "create_investigation_stream", stream)
    monkeypatch.setattr(server_simple, "_team_identity_by_thread", {})
    return TestClient(server_simple.app)


def _investigate(client, org, thread="thread-1", **extra):
    return client.post(
        "/investigate",
        headers={"Authorization": f"Bearer {org}"},
        json={"prompt": "p", "thread_id": thread, **extra},
    )


def _config_service(monkeypatch, handler):
    transport = httpx.MockTransport(handler)
    for method in ("get", "post"):

        def call(url, _method=method, **kwargs):
            with httpx.Client(transport=transport) as c:
                return c.request(_method.upper(), url, **kwargs)

        monkeypatch.setattr(server_simple.httpx, method, call)


def test_ownership_survives_a_restart(client):
    assert _investigate(client, "org-a").status_code == 200
    server_simple._team_identity_by_thread.clear()
    assert _investigate(client, "org-b").status_code == 403
    assert _investigate(client, "org-a").status_code == 200


@pytest.mark.parametrize("thread", ["t/", "t/.", "../t", "t%2F", "a b", "x" * 129, "t\n"])
def test_unsafe_thread_ids_are_400(client, thread):
    assert _investigate(client, "org-a", thread).status_code == 400


@pytest.mark.parametrize(
    "upstream,expected",
    [(200, None), (409, 403), (404, 503), (500, 503), (401, 503)],
)
def test_claim_maps_config_service_answers(client, monkeypatch, upstream, expected):
    _config_service(monkeypatch, lambda r: httpx.Response(upstream, json={}))
    if expected is None:
        real_claim_thread("t", "org", "team")
        return
    with pytest.raises(HTTPException) as e:
        real_claim_thread("t", "org", "team")
    assert e.value.status_code == expected


def test_claim_outage_is_503(client, monkeypatch):
    def down(request):
        raise httpx.ConnectError("down")

    _config_service(monkeypatch, down)
    monkeypatch.setattr(server_simple, "_claim_thread", real_claim_thread)
    resp = _investigate(client, "org-a")
    assert resp.status_code == 503
    assert resp.json()["detail"]


def test_resuming_another_teams_session_is_403(client, monkeypatch):
    def handler(request):
        mine = request.url.params["org_id"] == "org-a"
        return httpx.Response(200, json={"exists": mine})

    _config_service(monkeypatch, handler)
    extra = {"resume_session_id": "11111111-2222-3333-4444-555555555555"}
    assert _investigate(client, "org-a", "t-a", **extra).status_code == 200
    assert _investigate(client, "org-b", "t-b", **extra).status_code == 403


def test_attachments_only_from_allowed_hosts(client, monkeypatch):
    def attach(url):
        return _investigate(
            client,
            "org-a",
            file_attachments=[
                {
                    "download_url": url,
                    "auth_header": "Bearer x",
                    "filename": "f",
                    "size": 1,
                    "media_type": "text/plain",
                }
            ],
        ).status_code

    assert attach("http://169.254.169.254/latest/meta-data") == 400
    assert attach("https://files.slack.com@evil.example/x") == 400
    assert attach("file:///etc/passwd") == 400
    assert attach("https://files.slack.com/x") == 200
    monkeypatch.setenv("ALLOWED_DOWNLOAD_HOSTS", "files.example.com")
    assert attach("https://files.example.com/x") == 200


def test_running_investigations_are_capped_per_team(client, monkeypatch):
    monkeypatch.setattr(server_simple, "_investigation_slots", sma.InvestigationSlots(2))
    assert _investigate(client, "org-a", "a1").status_code == 200
    assert _investigate(client, "org-a", "a2").status_code == 200
    refused = _investigate(client, "org-a", "a3")
    assert refused.status_code == 429
    assert int(refused.headers["Retry-After"]) > 0
    assert _investigate(client, "org-a", "a2").status_code == 200
    assert _investigate(client, "org-b", "b1").status_code == 200


def test_messages_and_answers_are_limited(client, monkeypatch):
    monkeypatch.setattr(
        server_simple, "_message_rate_limiter", sma.SlidingWindowRateLimiter(1, 60)
    )
    headers = {"Authorization": "Bearer org-a"}
    url = "/threads/none/queue-message"
    assert client.post(url, headers=headers, json={"message": "m"}).status_code != 429
    resp = client.post("/answer", headers=headers, json={"thread_id": "none", "answers": {}})
    assert resp.status_code == 429
    assert "Retry-After" in resp.headers


@pytest.mark.parametrize("value,expected", [("", 30), ("abc", 30), ("0", 30), ("-1", 30), ("7", 7)])
def test_bad_limits_fall_back_to_the_default(monkeypatch, value, expected):  # pragma: allowlist secret
    monkeypatch.setenv("SIMPLE_MODE_INVESTIGATE_RATE_LIMIT", value)
    assert sma.positive_number("SIMPLE_MODE_INVESTIGATE_RATE_LIMIT", 30) == expected


def test_failed_logins_are_limited_but_known_tokens_are_not(client, monkeypatch):
    monkeypatch.setattr(sma, "_failed_logins", sma.FailedLoginLimiter(3, 60))
    good = {"Authorization": "Bearer org-a"}
    assert client.get("/memory/none", headers=good).status_code == 404
    monkeypatch.setattr(sma, "_auth_me", lambda token, url: (None, 401))
    codes = [
        client.get("/memory/none", headers={"Authorization": f"Bearer bad-{i}"}).status_code
        for i in range(5)
    ]
    assert codes == [401, 401, 401, 429, 429]
    monkeypatch.setattr(
        sma, "_auth_me", lambda token, url: ({"org_id": token, "team_node_id": "t"}, 200)
    )
    assert client.get("/memory/none", headers=good).status_code == 404


def test_auth_cache_keeps_answers_but_not_outages(monkeypatch):
    calls = []

    def get(url, headers, timeout):
        calls.append(url)
        if len(calls) == 1:
            raise httpx.ConnectError("down")
        return httpx.Response(200, json={"org_id": "o", "team_node_id": "t"})

    monkeypatch.setattr(sma.httpx, "get", get)
    assert real_auth_me("tok", "http://cfg") == (None, None)
    assert real_auth_me("tok", "http://cfg")[1] == 200
    assert real_auth_me("tok", "http://cfg")[1] == 200
    assert len(calls) == 2
