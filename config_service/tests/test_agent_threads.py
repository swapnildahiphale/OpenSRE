"""A thread belongs to the team that first used it, across agent restarts."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from src.api.routes.internal import router as internal_router
from src.db import repository
from src.db.models import AgentRun, AgentThread
from src.db.session import get_db

_SECRET = "test-internal-shared-secret"  # pragma: allowlist secret
_HEADERS = {"X-Internal-Service": _SECRET}


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("INTERNAL_SERVICE_SECRET", _SECRET)
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    AgentRun.__table__.create(bind=engine)
    AgentThread.__table__.create(bind=engine)
    with sessionmaker(bind=engine)() as db:
        repository.create_agent_run(
            db,
            run_id="run-a",
            org_id="org-a",
            team_node_id="team",
            correlation_id="thread-1",
            trigger_source="web_ui",
            agent_name="planner",
        )
        repository.set_agent_run_sdk_session_id(
            db, run_id="run-a", sdk_session_id="session-a"
        )
        db.commit()
        app = FastAPI()
        app.include_router(internal_router)
        app.dependency_overrides[get_db] = lambda: db
        yield TestClient(app)


def _claim(client, org, team="team", headers=_HEADERS):
    return client.post(
        "/api/v1/internal/agent-threads/claim",
        headers=headers,
        json={"thread_id": "thread-1", "org_id": org, "team_node_id": team},
    ).status_code


def _has_session(client, org, sdk_session_id="session-a", thread="thread-1"):
    resp = client.get(
        "/api/v1/internal/agent-runs/has-sdk-session",
        headers=_HEADERS,
        params={
            "correlation_id": thread,
            "org_id": org,
            "team_node_id": "team",
            "sdk_session_id": sdk_session_id,
        },
    )
    assert resp.status_code == 200
    return resp.json()["exists"]


def test_first_team_owns_the_thread(client):
    assert _claim(client, "org-a") == 200
    assert _claim(client, "org-a") == 200
    assert _claim(client, "org-b") == 409
    assert _claim(client, "org-a", team="other-team") == 409


def test_claim_requires_the_internal_secret(client):
    assert _claim(client, "org-a", headers={}) == 401


def test_sdk_session_belongs_to_one_team_and_thread(client):
    assert _has_session(client, "org-a") is True  # pragma: allowlist secret
    assert _has_session(client, "org-b") is False
    assert _has_session(client, "org-a", sdk_session_id="other") is False
    assert _has_session(client, "org-a", thread="thread-2") is False
