"""Tests for /interrupt wiring in simple mode."""

from unittest.mock import MagicMock

import pytest
import server_simple
from fastapi.testclient import TestClient


@pytest.fixture
def client():
    return TestClient(server_simple.app)


@pytest.fixture(autouse=True)
def clear_active_sessions():
    server_simple._active_sessions.clear()
    yield
    server_simple._active_sessions.clear()


def test_interrupt_404_when_no_active_session(client, service_auth_headers):
    resp = client.post(
        "/interrupt",
        json={"thread_id": "missing-thread"},
        headers=service_auth_headers,
    )
    assert resp.status_code == 404


def test_interrupt_drains_session_generator(client, service_auth_headers):
    drained = []

    async def fake_interrupt():
        drained.append(True)
        yield MagicMock()

    session = MagicMock()
    session.interrupt = fake_interrupt
    server_simple._team_identity_by_thread["thread-1"] = (
        server_simple._ORG_ID,
        server_simple._TEAM_NODE_ID,
    )
    server_simple._active_sessions["thread-1"] = session

    resp = client.post(
        "/interrupt",
        json={"thread_id": "thread-1"},
        headers=service_auth_headers,
    )
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "thread_id": "thread-1"}
    assert drained == [True]


def test_interrupt_returns_500_when_session_raises(client, service_auth_headers):
    async def failing_interrupt():
        if False:
            yield MagicMock()
        raise RuntimeError("sdk interrupt failed")

    session = MagicMock()
    session.interrupt = failing_interrupt
    server_simple._team_identity_by_thread["thread-2"] = (
        server_simple._ORG_ID,
        server_simple._TEAM_NODE_ID,
    )
    server_simple._active_sessions["thread-2"] = session

    resp = client.post(
        "/interrupt",
        json={"thread_id": "thread-2"},
        headers=service_auth_headers,
    )
    assert resp.status_code == 500
    assert "sdk interrupt failed" in resp.json()["detail"]
