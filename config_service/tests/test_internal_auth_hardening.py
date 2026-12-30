"""Tests for fail-closed internal service authentication (#26, #28)."""  # pragma: allowlist secret

from __future__ import annotations

import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.api.auth import AdminPrincipal, require_admin  # pragma: allowlist secret
from src.api.internal_auth import verify_internal_service_header
from src.api.routes.internal import router as internal_router
from src.db.models import AgentRun, Integration, OrgNode, NodeType
from src.db.session import get_db

TEST_SECRET = "test-internal-shared-secret"  # pragma: allowlist secret


@pytest.fixture(autouse=True)
def _internal_secret(monkeypatch):
    monkeypatch.setenv("INTERNAL_SERVICE_SECRET", TEST_SECRET)  # pragma: allowlist secret


def _internal_headers(*, org_id: str | None = None) -> dict[str, str]:
    headers = {"X-Internal-Service": TEST_SECRET}  # pragma: allowlist secret
    if org_id:
        headers["X-Org-Id"] = org_id
    return headers


class TestVerifyInternalServiceHeader:
    def test_missing_configured_secret_rejects(self, monkeypatch):
        monkeypatch.delenv("INTERNAL_SERVICE_SECRET", raising=False)
        with pytest.raises(HTTPException) as exc:
            verify_internal_service_header("anything")
        assert exc.value.status_code == 503

    def test_missing_header_rejects(self):
        with pytest.raises(HTTPException) as exc:
            verify_internal_service_header("")
        assert exc.value.status_code == 401

    def test_wrong_secret_rejects(self):
        with pytest.raises(HTTPException) as exc:
            verify_internal_service_header("wrong-secret")
        assert exc.value.status_code == 403

    def test_header_only_name_rejects(self):
        with pytest.raises(HTTPException) as exc:
            verify_internal_service_header("sre-agent")
        assert exc.value.status_code == 403

    def test_agent_literal_rejects(self):
        with pytest.raises(HTTPException) as exc:
            verify_internal_service_header("agent")
        assert exc.value.status_code == 403

    def test_correct_secret_accepted(self):
        verify_internal_service_header(TEST_SECRET)  # pragma: allowlist secret


class TestAdminInternalBypassRemoved:
    @pytest.mark.parametrize("header", ["agent", "sre-agent", TEST_SECRET])
    def test_internal_header_does_not_grant_admin(self, monkeypatch, header):  # pragma: allowlist secret
        monkeypatch.setenv("ADMIN_TOKEN", "admin-secret")
        monkeypatch.setenv("ADMIN_AUTH_MODE", "token")
        app = FastAPI()

        @app.get("/admin-only")  # pragma: allowlist secret
        def admin_only(principal: AdminPrincipal = Depends(require_admin)):  # pragma: allowlist secret
            return {"subject": principal.subject}

        client = TestClient(app)
        assert (
            client.get(
                "/admin-only", headers={"X-Internal-Service": header}  # pragma: allowlist secret
            ).status_code
            == 401
        )
        assert (
            client.get("/admin-only", headers={"X-Admin-Token": "admin-secret"})  # pragma: allowlist secret
        ).status_code == 200


@pytest.fixture()
def credentials_client(monkeypatch):
    from cryptography.fernet import Fernet

    monkeypatch.setenv("ENCRYPTION_KEY", Fernet.generate_key().decode())
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    for table in (OrgNode.__table__, Integration.__table__):
        table.create(engine, checkfirst=True)
    SessionLocal = sessionmaker(bind=engine)

    with SessionLocal() as s:
        s.add(
            OrgNode(
                org_id="org-a",
                node_id="root",
                parent_id=None,
                node_type=NodeType.org,
                name="Org A",
            )
        )
        s.add(
            Integration(
                org_id="org-a",
                integration_id="pagerduty",
                status="configured",
                config={"api_token": "pd-secret"},
            )
        )
        s.commit()

    app = FastAPI()
    app.include_router(internal_router)

    def override_get_db():
        with SessionLocal() as s:
            yield s

    app.dependency_overrides[get_db] = override_get_db
    yield TestClient(app), SessionLocal


class TestCredentialOrgScope:
    def test_cross_org_credential_read_rejected(self, credentials_client):
        client, _ = credentials_client
        resp = client.get(
            "/api/v1/internal/credentials/org-a/pagerduty",
            headers=_internal_headers(org_id="org-b"),
        )
        assert resp.status_code == 403

    def test_matching_org_returns_credentials(self, credentials_client):
        client, _ = credentials_client
        resp = client.get(
            "/api/v1/internal/credentials/org-a/pagerduty",
            headers=_internal_headers(org_id="org-a"),
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["config"]["api_token"] == "pd-secret"

    def test_missing_encryption_key_returns_503(self, credentials_client, monkeypatch):
        monkeypatch.delenv("ENCRYPTION_KEY", raising=False)
        client, _ = credentials_client
        resp = client.get(
            "/api/v1/internal/credentials/org-a/pagerduty",
            headers=_internal_headers(org_id="org-a"),
        )
        assert resp.status_code == 503
        assert "Column encryption" in resp.json()["detail"]


@pytest.fixture()
def sdk_session_client():
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    AgentRun.__table__.create(bind=engine)
    SessionLocal = sessionmaker(bind=engine)
    with SessionLocal() as s:
        s.add(
            AgentRun(
                id="run-1",
                org_id="org-a",
                team_node_id="team-1",
                correlation_id="t1",
                agent_name="investigator",
                status="running",
                trigger_source="web_ui",
            )
        )
        s.commit()

    app = FastAPI()
    app.include_router(internal_router)

    def override_get_db():
        with SessionLocal() as s:
            yield s

    app.dependency_overrides[get_db] = override_get_db
    return TestClient(app)


def test_internal_route_rejects_without_secret_config(sdk_session_client, monkeypatch):
    monkeypatch.delenv("INTERNAL_SERVICE_SECRET", raising=False)
    resp = sdk_session_client.put(
        "/api/v1/internal/agent-runs/run-1/sdk-session",
        headers={"X-Internal-Service": "sre-agent"},
        json={"sdk_session_id": "sess"},
    )
    assert resp.status_code == 503


def test_internal_route_accepts_valid_secret(sdk_session_client):
    resp = sdk_session_client.put(
        "/api/v1/internal/agent-runs/run-1/sdk-session",
        headers=_internal_headers(),
        json={"sdk_session_id": "sess"},
    )
    assert resp.status_code == 200
