"""Adversarial checks for simple-mode auth. Each asserts the desired behaviour."""

import asyncio
import time

import httpx
import pytest
import server_simple
import simple_mode_auth as sma
from starlette.requests import Request

TEAMS = {
    "tok-a": ("org-a", "t1"),
    "tok-b": ("org-b", "t1"),
    "tok-a-second": ("org-a", "t1"),
    # Real JWTs share the encoded header, which is longer than 24 characters.
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.aaa.sig": ("org-a", "t1"),
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.bbb.sig": ("org-b", "t1"),
}


@pytest.fixture(autouse=True)  # pragma: allowlist secret
def two_orgs(monkeypatch):
    def fake(token, url):
        if token not in TEAMS:
            return None, 401
        org, team = TEAMS[token]
        return {"org_id": org, "team_node_id": team}, 200

    monkeypatch.setattr(sma, "_auth_me", fake)


def _client():
    transport = httpx.ASGITransport(app=server_simple.app, raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url="http://t")


def _get(path, token):
    async def go():
        async with _client() as c:
            return await c.get(
                path, headers=[(b"authorization", b"Bearer " + token.encode("latin-1"))]
            )

    return asyncio.run(go())


def _key(token):
    req = Request(
        {
            "type": "http",
            "headers": [(b"authorization", b"Bearer " + token.encode())],
        }
    )
    return sma.authenticate_request(
        req, config_service_url="http://x", fallback_org_id="o", fallback_team_id="t"
    ).rate_limit_key


def test_non_ascii_token_is_401():
    assert _get("/memory/stats", "t\xf6ken").status_code == 401


@pytest.mark.parametrize("alias", ["./victim", "victim/", "../sessions/victim"])
def test_path_alias_cannot_reach_another_teams_thread(alias, monkeypatch):
    monkeypatch.setitem(
        server_simple._team_identity_by_thread, "victim", ("org-a", "t1")
    )

    async def no_stream(*a, **k):
        yield "data: {}\n\n"

    monkeypatch.setattr(server_simple, "create_investigation_stream", no_stream)

    async def go():
        async with _client() as c:
            return await c.post(
                "/investigate",
                headers={"Authorization": "Bearer tok-b"},
                json={"thread_id": alias, "prompt": "x"},
            )

    assert asyncio.run(go()).status_code in (400, 403, 422)


def test_rate_limit_is_per_team_not_per_token():
    assert _key("tok-a") == _key("tok-a-second")


def test_jwt_callers_from_different_orgs_do_not_share_a_bucket():
    a, b = [t for t in TEAMS if t.startswith("eyJ")]
    assert _key(a) != _key(b)


def test_config_service_outage_is_503(monkeypatch):
    monkeypatch.setattr(sma, "_auth_me", lambda *a: (None, None))
    assert _get("/memory/stats", "tok-a").status_code == 503


def test_slow_auth_me_does_not_block_other_requests(monkeypatch):
    def slow(*a):
        time.sleep(1)
        return None, 401

    monkeypatch.setattr(sma, "_auth_me", slow)

    async def go():
        async with _client() as c:
            bad = asyncio.create_task(
                c.get("/memory/stats", headers={"Authorization": "Bearer junk"})
            )
            start = time.monotonic()
            await asyncio.sleep(0.05)
            await c.get("/health")
            elapsed = time.monotonic() - start
            await bad
            return elapsed

    assert asyncio.run(go()) < 0.5


def test_backstop_ends_the_client_stream(monkeypatch):
    class Hung:
        is_running = True  # pragma: allowlist secret
        session_id = "s"
        _was_interrupted = False
        client = None

        async def execute(self, prompt, images=None):
            await asyncio.sleep(30)
            yield None

        async def cleanup(self):
            pass

    async def start(*a):
        return Hung()

    monkeypatch.setenv("AGENT_TIMEOUT_SECONDS", "1")
    monkeypatch.setenv("AGENT_TURN_TIMEOUT_GRACE_SECONDS", "0")
    monkeypatch.setattr(server_simple, "_start_interactive_session", start)
    monkeypatch.setattr(server_simple, "_create_agent_run", lambda **k: "run")
    monkeypatch.setattr(server_simple, "write_thread_run_id", lambda *a, **k: None)
    monkeypatch.setattr(server_simple, "_lookup_latest_sdk_session_id", lambda t: None)
    monkeypatch.setattr(
        server_simple, "_finalize_running_rows_for_thread", lambda t: None
    )
    monkeypatch.setattr(server_simple, "finalize_investigation", lambda **k: None)

    async def go():
        seen = []

        async def consume():
            async for chunk in server_simple.create_investigation_stream(
                "hung", "p", True  # pragma: allowlist secret
            ):
                seen.append(chunk)

        try:
            await asyncio.wait_for(consume(), timeout=4)
            return seen, True  # pragma: allowlist secret
        except asyncio.TimeoutError:
            return seen, False
        finally:
            server_simple._background_tasks["hung"].cancel()

    seen, closed = asyncio.run(go())
    assert any('"error"' in s for s in seen)
    assert closed, "error was sent but the stream stayed open"
