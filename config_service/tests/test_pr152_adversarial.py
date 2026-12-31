"""Adversarial checks for PR #152. Every test states the desired secure behaviour."""

import re
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from src.api.routes import config_v2, internal, k8s_clusters
from src.crypto import encryption
from src.db.models import Integration, NodeType, OrgNode
from src.db.session import get_db

SECRET = "test-shared-secret"
SPOOFED = {"X-Org-Id": "globex", "X-Team-Node-Id": "t1"}


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("INTERNAL_SERVICE_SECRET", SECRET)
    monkeypatch.setenv("ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(encryption, "_encryption_service", None)
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    for model in (OrgNode, Integration):
        model.__table__.create(engine)
    make_session = sessionmaker(bind=engine)
    with make_session() as s:
        s.add(OrgNode(org_id="acme", node_id="root", node_type=NodeType.org))
        s.add(
            Integration(
                org_id="acme",
                integration_id="pd",
                status="configured",
                config={"api_token": "plain"},
            )
        )
        s.commit()

    def db():
        with make_session() as s:
            yield s

    app = FastAPI()
    for r in (
        internal.router,
        k8s_clusters.internal_router,
        k8s_clusters.router,
        config_v2.router,
    ):
        app.include_router(r)
    app.dependency_overrides[get_db] = db
    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/api/v1/internal/k8s-clusters/by-token/x"),
        ("PUT", "/api/v1/internal/k8s-clusters/x/status"),
    ],
)
def test_internal_cluster_routes_require_secret(client, method, path):
    assert client.request(method, path, json={"status": "error"}).status_code == 401


@pytest.mark.parametrize("bearer", [{}, {"Authorization": "Bearer invalid"}])
@pytest.mark.parametrize(
    "path", ["/api/v1/config/me", "/api/v1/config/me/raw", "/api/v1/team/k8s-clusters"]
)
def test_identity_headers_alone_are_not_authentication(client, path, bearer):
    assert client.get(path, headers={**SPOOFED, **bearer}).status_code == 401


def test_non_ascii_service_header_is_403_not_500(client):
    r = client.get(
        "/api/v1/internal/credentials/acme/pd",
        headers={"X-Internal-Service": b"\xe9", "X-Org-Id": "acme"},
    )
    assert r.status_code == 403


def test_wrong_encryption_key_fails_closed(client, monkeypatch):
    monkeypatch.setenv("ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(encryption, "_encryption_service", None)
    r = client.get(
        "/api/v1/internal/credentials/acme/pd",
        headers={"X-Internal-Service": SECRET, "X-Org-Id": "acme"},
    )
    assert r.status_code == 503


def test_cleanup_cronjob_has_no_text_after_line_continuation():
    chart = Path(__file__).parents[2] / "charts/opensre/templates"
    text = (chart / "agent-runs-cleanup-cronjob.yaml").read_text()
    assert not re.findall(r"\\[ \t]+\S.*$", text, re.M)
