"""Routes that fetch a URL a user typed: private targets are refused, answers are not repeated."""

import asyncio
import logging

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from src.api.routes import security, sso
from src.core import outbound_guard
from src.db.models import SSOConfig

SECRET = "internal-secret-value"
PRIVATE = ["http://169.254.169.254", "http://localhost:8080", "http://10.0.0.1", "http://[::1]"]  # pragma: allowlist secret


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setenv("SSO_CLIENT_SECRET", "client-secret")
    monkeypatch.delenv("OUTBOUND_PRIVATE_ALLOWLIST", raising=False)
    engine = create_engine("sqlite://")
    SSOConfig.__table__.create(engine)
    with Session(engine) as session:
        yield session


@pytest.fixture
def upstream(monkeypatch):
    """Answers every request that passes the address check, and records it."""
    seen = []

    async def handle(self, request):
        seen.append(request)
        return upstream.answer

    async def getaddrinfo(self, host, port, **kwargs):  # pragma: allowlist secret
        if host.endswith(".example"):
            address = "8.8.8.8"
        else:
            address = "127.0.0.1" if host == "localhost" else host  # pragma: allowlist secret
        return [(2, 1, 6, "", (address, port))]

    upstream.answer = httpx.Response(200, stream=httpx.ByteStream(b"{}"))
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", getaddrinfo)  # pragma: allowlist secret
    upstream.seen = seen
    return upstream


def _answer(status, body):
    return httpx.Response(status, stream=httpx.ByteStream(body.encode()))


def _test_sso(db, issuer):
    return asyncio.run(
        security.test_sso_config(
            "org", security.SSOTestRequest(issuer=issuer), db=db, admin=_admin()  # pragma: allowlist secret
        )
    )


def _test_datadog(db, site):
    config = {"api_key": "k", "app_key": "a", "site": site}
    return asyncio.run(
        security.test_integration(
            "org",
            "datadog",
            security.IntegrationTestRequest(config=config),
            db=db,
            admin=_admin(),  # pragma: allowlist secret
        )
    )


def _admin():  # pragma: allowlist secret
    from src.api.auth import AdminPrincipal  # pragma: allowlist secret

    return AdminPrincipal(auth_kind="admin_token", subject="test", email=None, claims={})  # pragma: allowlist secret


def _exchange(db, **config):
    db.add(SSOConfig(org_id="org", enabled=True, client_id="c", **config))  # pragma: allowlist secret
    db.commit()
    body = sso.TokenExchangeRequest(org_id="org", code="x", redirect_uri="https://ui.example/cb")
    with pytest.raises(HTTPException) as e:
        asyncio.run(sso.exchange_auth_code(body, db=db))
    return e.value


@pytest.mark.parametrize("target", PRIVATE)
def test_private_targets_are_refused(db, upstream, target):
    result = _test_sso(db, target)
    assert not result.success and "OUTBOUND_PRIVATE_ALLOWLIST" in result.message

    error = _exchange(db, provider_type="oidc", issuer=target)
    assert error.status_code == 400 and "OUTBOUND_PRIVATE_ALLOWLIST" in error.detail
    assert upstream.seen == []


def test_datadog_site_cannot_point_inside(db, upstream, monkeypatch):
    async def private(self, host, port, **kwargs):
        return [(2, 1, 6, "", ("10.0.0.1", port))]

    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", private)  # pragma: allowlist secret
    result = _test_datadog(db, "corp.internal")
    assert not result.success and "OUTBOUND_PRIVATE_ALLOWLIST" in result.message
    assert upstream.seen == []


def test_public_targets_still_work(db, upstream):
    upstream.answer = _answer(200, '{"authorization_endpoint": "https://idp.example/a"}')
    assert _test_sso(db, "https://idp.example/").success
    assert upstream.seen[0].headers["Host"] == "idp.example"
    upstream.answer = _answer(200, "{}")
    assert _test_datadog(db, "datadoghq.example").success
    assert upstream.seen[1].headers["DD-API-KEY"] == "k"


@pytest.mark.parametrize("status,body", [(200, SECRET), (200, f'"{SECRET}"'), (500, SECRET)])
def test_sso_test_does_not_repeat_the_answer(db, upstream, status, body):
    upstream.answer = _answer(status, body)
    result = _test_sso(db, "https://idp.example")
    assert not result.success
    assert SECRET not in result.message


def test_connection_errors_are_not_repeated(db, upstream, monkeypatch):
    async def fail(self, request):
        raise httpx.ConnectError(SECRET)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", fail)
    assert _test_sso(db, "https://idp.example").message == "Connection error"
    assert SECRET not in _exchange(db, provider_type="oidc", issuer="https://idp.example").detail


@pytest.mark.parametrize("provider", ["oidc", "azure"])
def test_token_exchange_reports_only_the_oauth_error_code(db, upstream, caplog, provider):
    upstream.answer = _answer(400, f'{{"error": "invalid_grant", "error_description": "{SECRET}"}}')
    with caplog.at_level(logging.WARNING):
        error = _exchange(db, provider_type=provider, issuer="https://idp.example")
    assert error.detail == "Token exchange failed: HTTP 400 (invalid_grant)"
    assert SECRET in caplog.text


def test_token_exchange_drops_an_error_code_that_is_not_one(db, upstream):
    upstream.answer = _answer(400, f'{{"error": "<b>{SECRET}</b>"}}')
    error = _exchange(db, provider_type="oidc", issuer="https://idp.example")
    assert error.detail == "Token exchange failed: HTTP 400"


def test_guard_module_is_the_one_the_routes_use():
    assert security.guarded_fetch is outbound_guard.guarded_fetch is sso.guarded_fetch
