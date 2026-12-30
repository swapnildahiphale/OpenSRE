"""Tenant isolation: identity comes only from verified credentials."""

import time

import jwt
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from src.api.internal_auth import SERVICE_TOKEN_AUDIENCE
from src.api.main import create_app
from src.api.routes import auth_me
from src.core.impersonation import verify_team_impersonation_token
from src.core.security import hash_token
from src.db import session as db_session_module
from src.db.base import Base
from src.db.models import (
    GitHubInstallation,
    Integration,
    NodeType,
    OrgAdminToken,  # pragma: allowlist secret
    OrgNode,
    PendingKnowledgeTeaching,
    PendingRemediation,
    TeamToken,
)
from src.db.session import get_db

SECRET = "unit-test-shared-secret-0123456789abcdef"
PEPPER = "unit-test-pepper-0123456789abcdef"
ORGS = ("acme", "globex")


@pytest.fixture()
def ctx(monkeypatch):
    for name, value in {
        "INTERNAL_SERVICE_SECRET": SECRET,
        "TOKEN_PEPPER": PEPPER,
        "IMPERSONATION_JWT_SECRET": "unit-test-impersonation-0123456789abcdef",
        "ADMIN_TOKEN": "unit-test-admin",  # pragma: allowlist secret
        "ENCRYPTION_KEY": Fernet.generate_key().decode(),
        "TEAM_AUTH_MODE": "token",
        "ADMIN_AUTH_MODE": "token",  # pragma: allowlist secret
        "CONFIG_MODE": "",
        "DOTENV_AUTOLOAD": "0",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("INTERNAL_CREDENTIALS_REQUIRE_SIGNED_TOKEN", raising=False)
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    make_session = sessionmaker(bind=engine)
    with make_session() as s:
        for org in ORGS:
            s.add(OrgNode(org_id=org, node_id=org, node_type=NodeType.org, name=org))
            s.flush()
            s.add(
                OrgNode(
                    org_id=org,
                    node_id="t1",
                    parent_id=org,
                    node_type=NodeType.team,
                    name="T1",
                )
            )
            s.flush()
            s.add(
                TeamToken(
                    org_id=org,
                    team_node_id="t1",
                    token_id=f"{org}-team",
                    token_hash=hash_token("s", pepper=PEPPER),
                )
            )
            s.add(
                OrgAdminToken(  # pragma: allowlist secret
                    org_id=org,
                    token_id=f"{org}-admin",  # pragma: allowlist secret
                    token_hash=hash_token("s", pepper=PEPPER),
                )
            )
            s.add(
                Integration(
                    org_id=org,
                    integration_id="pd",
                    status="configured",
                    config={"api_token": f"{org}-secret"},
                )
            )
        s.add(
            GitHubInstallation(
                id="gh1",
                installation_id=1,
                app_id=1,
                account_id=1,
                account_login="acme-gh",
                account_type="Organization",
                org_id="acme",
                team_node_id="t1",
                repositories=["acme/private"],
                status="active",
            )
        )
        s.add(
            GitHubInstallation(
                id="gh2",
                installation_id=2,
                app_id=1,
                account_id=2,
                account_login="unlinked",
                account_type="Organization",
                status="active",
            )
        )
        s.commit()

    def db():
        with make_session() as s:
            yield s

    monkeypatch.setattr(db_session_module, "get_db", db)
    app = create_app()
    app.dependency_overrides[get_db] = db
    app.dependency_overrides[auth_me.get_db] = db
    client = TestClient(app, raise_server_exceptions=False)
    client.make_session = make_session
    return client


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def service_token(org="acme", *, secret=SECRET, ttl=60, iat=None, **claims):
    now = int(time.time()) if iat is None else iat
    return jwt.encode(
        {
            "iss": "sre-agent",
            "aud": SERVICE_TOKEN_AUDIENCE,
            "org_id": org,
            "iat": now,
            "exp": now + ttl,
            **claims,
        },
        secret,
        algorithm="HS256",
    )


def internal(value, org=None):
    return {"X-Internal-Service": value, **({"X-Org-Id": org} if org else {})}


def mint(client, org="acme", team="t1", header=None):
    return client.post(
        "/api/v1/internal/team-tokens",
        headers=header or internal(service_token(org)),
        json={"org_id": org, "team_node_id": team},
    )


# --- bearer identity ---------------------------------------------------------


def test_team_token_wins_over_spoofed_headers(ctx):
    r = ctx.get(
        "/api/v1/config/me/raw",
        headers={
            **bearer("acme-team.s"),
            "X-Org-Id": "globex",
            "X-Team-Node-Id": "t1",
        },
    )
    assert r.status_code == 200
    assert "acme" in r.json()["lineage"] and "globex" not in r.json()["lineage"]


def test_spoofed_headers_cannot_change_another_orgs_config(ctx):
    r = ctx.patch(
        "/api/v1/config/me",
        headers={"X-Org-Id": "globex", "X-Team-Node-Id": "t1"},
        json={"config": {"team_name": "pwned"}},
    )
    assert r.status_code == 401


def test_org_admin_token_still_reaches_org_settings(ctx):  # pragma: allowlist secret
    path = "/api/v1/config/me/org-settings"
    assert ctx.get(path, headers=bearer("acme-admin.s")).status_code == 200  # pragma: allowlist secret
    assert ctx.get(path, headers={"X-Org-Id": "acme", "X-Team-Node-Id": "t1"}).status_code == 401


# --- signed service tokens ---------------------------------------------------


def test_service_token_reads_only_its_own_org(ctx):
    url = "/api/v1/internal/credentials/{}/pd"
    own = ctx.get(url.format("acme"), headers=internal(service_token("acme")))
    assert own.status_code == 200
    assert own.json()["config"]["api_token"] == "acme-secret"
    # X-Org-Id cannot widen the signed scope.
    other = ctx.get(url.format("globex"), headers=internal(service_token("acme"), "globex"))
    assert other.status_code == 403


@pytest.mark.parametrize(
    "token",
    [
        service_token(secret="another-secret-0123456789abcdef-xyz"),
        service_token(iat=int(time.time()) - 600),
        service_token(ttl=3600),  # pragma: allowlist secret
        service_token(aud="opensre-agent-runtime"),
        service_token(org=""),
        service_token(iss=""),
    ],
    ids=["wrong-key", "expired", "too-long-lived", "wrong-audience", "no-org", "no-service"],
)
def test_invalid_service_tokens_are_rejected(ctx, token):
    r = ctx.get("/api/v1/internal/credentials/acme/pd", headers=internal(token, "acme"))
    assert r.status_code == 403


def test_org_bound_token_is_refused_on_routes_without_org_scope(ctx):
    r = ctx.get(
        "/api/v1/internal/k8s-clusters/by-token/x",
        headers=internal(service_token("acme")),
    )
    assert r.status_code == 403
    assert (
        ctx.get(
            "/api/v1/internal/k8s-clusters/by-token/x", headers=internal(SECRET)
        ).status_code
        == 404
    )


def test_strict_mode_refuses_shared_secret_for_credentials(ctx, monkeypatch):
    monkeypatch.setenv("INTERNAL_CREDENTIALS_REQUIRE_SIGNED_TOKEN", "1")
    url = "/api/v1/internal/credentials/acme/pd"
    assert ctx.get(url, headers=internal(SECRET, "acme")).status_code == 403
    assert ctx.get(url, headers=internal(service_token("acme"))).status_code == 200


# --- team token minting ------------------------------------------------------


def test_minted_team_token_loads_only_that_teams_config(ctx):
    r = mint(ctx)
    assert r.status_code == 200
    token = r.json()["token"]
    claims = verify_team_impersonation_token(token)
    assert (claims["org_id"], claims["team_node_id"]) == ("acme", "t1")
    assert claims["sub"] == "service:sre-agent"
    raw = ctx.get("/api/v1/config/me/raw", headers=bearer(token))
    assert raw.status_code == 200 and "acme" in raw.json()["lineage"]


def test_minted_team_token_is_read_only(ctx):
    headers = bearer(mint(ctx).json()["token"])
    assert (
        ctx.patch(
            "/api/v1/config/me", headers=headers, json={"config": {}}
        ).status_code
        == 403
    )
    assert (
        ctx.put("/api/v1/config/me/org-settings", headers=headers, json={}).status_code
        == 403
    )
    assert (
        ctx.post(
            "/api/v1/team/k8s-clusters", headers=headers, json={"cluster_name": "x"}
        ).status_code
        == 403
    )
    assert ctx.get("/api/v1/team/k8s-clusters", headers=headers).status_code == 200


def test_mint_refuses_shared_secret_other_org_and_unknown_team(ctx):
    assert mint(ctx, header=internal(SECRET, "acme")).status_code == 403
    assert mint(ctx, header=internal(service_token("globex"))).status_code == 403
    assert mint(ctx, header={"X-Org-Id": "acme"}).status_code == 401
    assert mint(ctx, team="nope").status_code == 404


def test_minted_token_is_recorded_when_jti_allowlist_is_required(ctx, monkeypatch):
    monkeypatch.setenv("IMPERSONATION_JTI_DB_REQUIRE", "1")
    token = mint(ctx).json()["token"]
    assert ctx.get("/api/v1/config/me/raw", headers=bearer(token)).status_code == 200


# --- routes that used to need no login ---------------------------------------


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("POST", "/api/v1/remediations", {"action_type": "a", "target": "t", "reason": "r"}),
        ("POST", "/api/v1/teachings", {"content": "c"}),
        ("GET", "/api/v1/orgs/acme/teams/t1/pending-teachings", None),
        ("PATCH", "/api/v1/pending-teachings/x", {"status": "approved"}),
        ("GET", "/api/v1/dependencies/teams/t1/graph", None),
        ("GET", "/api/v1/dependencies/teams/t1/services/x", None),
        ("GET", "/api/v1/dependencies/teams/t1/related-services?service_name=x", None),
        ("GET", "/github/installations/1", None),
    ],
)
def test_formerly_open_routes_require_auth(ctx, method, path, body):
    r = ctx.request(method, path, json=body, headers={"X-Org-Id": "acme"})
    assert r.status_code == 401


@pytest.mark.parametrize(
    "path,body,model",
    [
        (
            "/api/v1/remediations",
            {"action_type": "a", "target": "t", "reason": "r"},
            PendingRemediation,
        ),
        ("/api/v1/teachings", {"content": "c"}, PendingKnowledgeTeaching),
    ],
)
def test_proposals_are_written_to_the_verified_org(ctx, path, body, model):
    spoof = {"X-Org-Id": "globex", "X-Team-Node-Id": "t9"}
    r = ctx.post(path, json=body, headers={**bearer("acme-team.s"), **spoof})
    assert r.status_code == 201, r.text
    with ctx.make_session() as s:
        row = s.query(model).one()
        assert (row.org_id, row.team_node_id) == ("acme", "t1")
    assert (
        ctx.post(path, json=body, headers={**bearer("acme-admin.s"), **spoof})  # pragma: allowlist secret
    ).status_code == 403
    assert (
        ctx.post(path, json=body, headers=bearer("unit-test-admin")).status_code == 400  # pragma: allowlist secret
    )
    service = {**internal(SECRET, "acme"), "X-Team-Node-Id": "t1"}
    assert ctx.post(path, json=body, headers=service).status_code == 201


@pytest.mark.parametrize(
    "token,installation,status",
    [
        ("acme-team.s", 1, 200),
        ("acme-admin.s", 1, 200),  # pragma: allowlist secret
        ("unit-test-admin", 1, 200),  # pragma: allowlist secret
        ("globex-team.s", 1, 404),
        ("globex-admin.s", 1, 404),  # pragma: allowlist secret
        ("acme-team.s", 2, 404),
        ("unit-test-admin", 2, 200),  # pragma: allowlist secret
    ],
)
def test_github_installation_is_visible_to_its_owner_only(ctx, token, installation, status):
    r = ctx.get(f"/github/installations/{installation}", headers=bearer(token))
    assert r.status_code == status


# --- fail closed, with a clear status ----------------------------------------


def test_published_secrets_are_refused(ctx, monkeypatch):
    monkeypatch.setenv("INTERNAL_SERVICE_SECRET", "opensre-local-internal-auth-dev-token")  # pragma: allowlist secret
    r = ctx.get(
        "/api/v1/internal/credentials/acme/pd",
        headers=internal("opensre-local-internal-auth-dev-token", "acme"),  # pragma: allowlist secret
    )
    assert r.status_code == 503 and "INTERNAL_SERVICE_SECRET" in r.json()["detail"]

    monkeypatch.setenv("ADMIN_TOKEN", "local-admin-token")  # pragma: allowlist secret
    r = ctx.get("/api/v1/auth/me", headers=bearer("local-admin-token"))  # pragma: allowlist secret
    assert r.status_code == 503 and "ADMIN_TOKEN" in r.json()["detail"]  # pragma: allowlist secret

    monkeypatch.setenv("TOKEN_PEPPER", "change-me")
    r = ctx.get("/api/v1/config/me", headers=bearer("acme-team.s"))
    assert r.status_code == 503 and "TOKEN_PEPPER" in r.json()["detail"]


def test_non_ascii_admin_token_is_401(ctx):  # pragma: allowlist secret
    r = ctx.get("/api/v1/auth/me", headers={"Authorization": b"Bearer \xe9"})
    assert r.status_code == 401


def test_database_outage_is_503(ctx):
    def broken():
        raise OperationalError("SELECT 1", {}, Exception("connection refused"))
        yield

    ctx.app.dependency_overrides[get_db] = broken
    r = ctx.get("/api/v1/config/me", headers=bearer("acme-team.s"))
    assert r.status_code == 503
    assert "refused" not in r.text
