"""Tenant isolation: identity comes only from verified credentials."""

import re
import time

import jwt
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from src.api.auth import require_team_auth
from src.api.internal_auth import SERVICE_TOKEN_AUDIENCE
from src.api.main import create_app
from src.api.routes import (
    admin,  # pragma: allowlist secret
    auth_me,
    k8s_clusters,
    scheduled_jobs,
    team,
    templates,
)
from src.core.impersonation import verify_team_impersonation_token
from src.core.security import hash_token
from src.crypto import encryption
from src.db import session as db_session_module
from src.db.base import Base
from src.db.models import (
    GitHubInstallation,
    Integration,
    K8sCluster,
    K8sClusterStatus,
    NodeType,
    OrgAdminToken,  # pragma: allowlist secret
    OrgNode,
    PendingKnowledgeTeaching,
    PendingRemediation,
    SlackApp,
    SlackInstallation,
    TeamToken,
)
from src.db.session import get_db

SECRET = "unit-test-shared-secret-0123456789abcdef"
PEPPER = "unit-test-pepper-0123456789abcdef"
ORGS = ("acme", "globex")
CLUSTERS = "/api/v1/team/k8s-clusters"
SPOOFED = {"X-Org-Id": "globex", "X-Team-Node-Id": "globex"}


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
    app.dependency_overrides[admin.get_db] = db  # pragma: allowlist secret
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


@pytest.mark.parametrize(
    "extra", [{}, bearer("x.y"), bearer("junk")], ids=["headers-only", "bad-token", "junk"]
)
def test_spoofed_headers_cannot_touch_another_orgs_clusters(ctx, extra):
    owner = bearer("globex-team.s")
    with ctx.make_session() as s:
        s.add(
            K8sCluster(
                id="victim-id",
                org_id="globex",
                team_node_id="globex",
                cluster_name="victim",
                token_id="victim-token",
                status=K8sClusterStatus.disconnected,
            )
        )
        s.commit()
    cluster = f"{CLUSTERS}/victim-id"
    headers = {**SPOOFED, **extra}
    assert ctx.get(CLUSTERS, headers=headers).status_code == 401
    assert ctx.get(cluster, headers=headers).status_code == 401
    created = ctx.post(CLUSTERS, headers=headers, json={"cluster_name": "evil"})
    assert created.status_code == 401
    assert ctx.delete(cluster, headers=headers).status_code == 401
    other = {**SPOOFED, **bearer("acme-team.s")}
    assert ctx.get(cluster, headers=other).status_code == 404
    assert ctx.delete(cluster, headers=other).status_code == 404
    assert ctx.get(CLUSTERS, headers=owner).status_code == 200
    with ctx.make_session() as s:
        assert [c.cluster_name for c in s.query(K8sCluster)] == ["victim"]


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


def _uses_team_auth(dependant):
    return dependant.call is require_team_auth or any(
        _uses_team_auth(d) for d in dependant.dependencies
    )


def test_read_only_token_is_refused_on_every_team_write(ctx):
    token = bearer(mint(ctx).json()["token"])
    writes = [
        (method, re.sub(r"{[^}]+}", "x", route.path))
        for module in (k8s_clusters, scheduled_jobs, team, templates)
        for route in module.router.routes
        if _uses_team_auth(route.dependant)
        for method in route.methods - {"GET", "HEAD", "OPTIONS"}
    ]
    for expected in (
        ("POST", "/api/v1/team/knowledge/documents"),
        ("POST", "/api/v1/team/pending-changes/x/approve"),
        ("POST", "/api/v1/config/me/scheduled-jobs"),
        ("DELETE", "/api/v1/config/me/scheduled-jobs/x"),
        ("POST", "/api/v1/team/templates/x/apply"),
        ("POST", CLUSTERS),
    ):
        assert expected in writes
    statuses = {w: ctx.request(*w, headers=token, json={}).status_code for w in writes}
    assert {w: s for w, s in statuses.items() if s != 403} == {}


@pytest.mark.parametrize(
    "path,body",
    [
        (
            "/api/v1/team/knowledge/documents",
            {"title": "t", "content": "c"},
        ),
        (
            "/api/v1/config/me/scheduled-jobs",
            {
                "name": "j",
                "schedule": "0 8 * * *",
                "agent_input": {"prompt": "p"},
            },
        ),
    ],
)
def test_only_a_read_only_token_is_refused_on_team_writes(ctx, path, body):
    token = bearer(mint(ctx).json()["token"])
    assert ctx.get(path, headers=token).status_code == 200
    assert ctx.post(path, headers=token, json=body).status_code == 403
    r = ctx.post(path, headers=bearer("acme-team.s"), json=body)
    assert r.status_code in (200, 201), r.text


def test_read_only_token_cannot_file_proposals(ctx):
    token = bearer(mint(ctx).json()["token"])
    r = ctx.post("/api/v1/remediations", headers=token, json={})
    assert r.status_code == 403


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


@pytest.fixture()
def rotated_key(ctx, monkeypatch):
    """The stored "pd" credential was saved with a key that is gone."""
    monkeypatch.setenv("ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(encryption, "_encryption_service", None)
    return "/api/v1/admin/orgs/acme/integrations"  # pragma: allowlist secret


@pytest.mark.parametrize("key", [None, "not-a-fernet-key"])
def test_saving_a_credential_without_a_usable_key_is_503(ctx, monkeypatch, key):
    if key is None:
        monkeypatch.delenv("ENCRYPTION_KEY")
    else:
        monkeypatch.setenv("ENCRYPTION_KEY", key)
    monkeypatch.setattr(encryption, "_encryption_service", None)
    r = ctx.put(
        "/api/v1/admin/orgs/acme/integrations/datadog",  # pragma: allowlist secret
        headers=bearer("acme-admin.s"),  # pragma: allowlist secret
        json={"config": {"api_key": "new"}},  # pragma: allowlist secret
    )
    assert r.status_code == 503 and "ENCRYPTION_KEY" in r.json()["detail"]
    r = ctx.post(
        "/api/v1/internal/slack/installations",
        headers=internal(SECRET),  # pragma: allowlist secret
        json={"team_id": "T9", "bot_token": "xoxb-new"},  # pragma: allowlist secret
    )
    assert r.status_code == 503 and "ENCRYPTION_KEY" in r.json()["detail"]


def test_undecryptable_credential_can_be_entered_again(ctx, rotated_key):
    read = "/api/v1/internal/credentials/acme/pd"
    service = internal(service_token("acme"))
    assert ctx.get(read, headers=service).status_code == 503
    r = ctx.put(
        f"{rotated_key}/pd",
        headers=bearer("acme-admin.s"),  # pragma: allowlist secret
        json={"status": "connected", "config": {"api_token": "new"}},
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "connected" and r.json()["error_message"] is None
    assert ctx.get(read, headers=service).json()["config"] == {"api_token": "new"}


def test_undecryptable_credential_is_flagged_not_fatal(ctx, rotated_key):
    operator = bearer("acme-admin.s")  # pragma: allowlist secret
    good = {"status": "connected", "config": {"api_key": "good"}}
    assert ctx.put(f"{rotated_key}/dd", headers=operator, json=good).status_code == 200
    # A change that leaves the credential alone must not hide that it is unreadable.
    renamed = ctx.put(f"{rotated_key}/pd", headers=operator, json={"display_name": "PD"})
    assert (renamed.status_code, renamed.json()["status"]) == (200, "error")

    r = ctx.get(rotated_key, headers=operator)
    assert r.status_code == 200, r.text
    rows = {i["integration_id"]: i for i in r.json()}
    assert rows["dd"]["config"] == {"api_key": "good"}
    assert (rows["pd"]["status"], rows["pd"]["config"]) == ("error", {})
    assert "ENCRYPTION_KEY" in rows["pd"]["error_message"]
    assert ctx.get(f"{rotated_key}/pd", headers=operator).json()["status"] == "error"
    health = ctx.get("/api/v1/admin/orgs/acme/health", headers=operator)  # pragma: allowlist secret
    assert health.status_code == 200
    assert {i["name"]: i["status"] for i in health.json()["integrations"]} == {
        "dd": "connected",
        "pd": "error",
    }


SLACK_APP = {"client_id": "id", "client_secret": "cs", "signing_secret": "ss"}
GITHUB_INSTALLATION = {
    "installation_id": 7,
    "app_id": 1,
    "account_id": 7,
    "account_login": "acme-gh7",
    "account_type": "Organization",
}


@pytest.fixture()
def app_credentials(ctx):
    """Slack and GitHub credentials saved with the first key (use before rotated_key)."""
    with ctx.make_session() as s:
        s.add(SlackApp(slug="main", display_name="Main", is_active=True, **SLACK_APP))  # pragma: allowlist secret
        s.add(SlackInstallation(id="s1", team_id="T1", bot_token="old", user_token="old"))
        s.add(GitHubInstallation(id="gh7", webhook_secret="old", **GITHUB_INSTALLATION))
        s.commit()


def test_slack_app_secrets_can_be_entered_again(ctx, app_credentials, rotated_key):
    app, service = "/api/v1/internal/slack/apps/main", internal(SECRET)
    assert ctx.get(app, headers=service).status_code == 503

    r = ctx.patch(app, headers=service, json={"client_secret": "new"})
    assert r.status_code == 200, r.text
    assert r.json()["client_secret"] == "new"
    assert r.json()["unreadable"] == ["client_id", "signing_secret"]
    # Still refused: a caller must not mistake an unreadable secret for an unset one.
    assert ctx.get(app, headers=service).status_code == 503

    r = ctx.patch(app, headers=service, json=SLACK_APP)
    assert (r.status_code, r.json()["unreadable"]) == (200, [])
    assert ctx.get(app, headers=service).json()["signing_secret"] == "ss"


def test_one_unreadable_slack_app_does_not_hide_the_others(ctx, app_credentials, rotated_key):
    apps, service = "/api/v1/internal/slack/apps", internal(SECRET)
    with ctx.make_session() as s:
        s.add(SlackApp(slug="other", display_name="Other", is_active=True, **SLACK_APP))  # pragma: allowlist secret
        s.commit()
    again = {"slug": "main", "display_name": "Main", **SLACK_APP}
    assert ctx.post(apps, headers=service, json=again).status_code == 409
    rows = {a["slug"]: a for a in ctx.get(apps, headers=service).json()}
    assert rows["other"]["client_secret"] == "cs" and rows["other"]["unreadable"] == []
    assert rows["main"]["client_secret"] is None
    assert rows["main"]["unreadable"] == sorted(SLACK_APP)
    assert ctx.delete(f"{apps}/main", headers=service).status_code == 200


def test_slack_installation_can_be_saved_again(ctx, app_credentials, rotated_key):
    path, service = "/api/v1/internal/slack/installations", internal(SECRET)
    find = f"{path}/find?team_id=T1"
    assert ctx.get(find, headers=service).status_code == 503
    r = ctx.post(path, headers=service, json={"team_id": "T1", "bot_token": "new"})
    assert r.status_code == 200, r.text
    assert (r.json()["id"], r.json()["bot_token"]) == ("s1", "new")
    assert ctx.get(find, headers=service).json()["bot_token"] == "new"


def test_github_installation_survives_a_key_change(ctx, app_credentials, rotated_key):
    path, service = "/api/v1/internal/github/installations", internal(SECRET)
    assert ctx.get(f"{path}/7", headers=service).status_code == 200
    link = {"org_id": "acme", "team_node_id": "t1"}
    assert ctx.patch(f"{path}/7/link", headers=service, json=link).status_code == 200
    for extra in ({}, {"webhook_secret": "new"}):
        r = ctx.post(path, headers=service, json={**GITHUB_INSTALLATION, **extra})
        assert r.status_code == 200, r.text
        assert r.json()["id"] == "gh7"
    with ctx.make_session() as s:
        assert s.get(GitHubInstallation, "gh7").webhook_secret == "new"


def test_missing_encryption_key_is_503(ctx, monkeypatch):
    monkeypatch.delenv("ENCRYPTION_KEY")
    monkeypatch.setattr(encryption, "_encryption_service", None)
    r = ctx.get(
        "/api/v1/admin/orgs/acme/integrations", headers=bearer("acme-admin.s")  # pragma: allowlist secret
    )
    assert r.status_code == 503
