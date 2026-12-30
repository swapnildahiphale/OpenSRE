import asyncio

import pytest
import server_simple
from agent import InteractiveAgentSession
from fastapi.testclient import TestClient


@pytest.fixture
def client():
    return TestClient(server_simple.app)


@pytest.fixture(autouse=True)
def clear_active_sessions():
    server_simple._active_sessions.clear()
    yield
    server_simple._active_sessions.clear()


def _session(thread_id: str, is_running: bool = False) -> InteractiveAgentSession:
    session = InteractiveAgentSession.__new__(InteractiveAgentSession)
    session.thread_id = thread_id
    session.is_running = is_running
    return session


def test_answer_returns_404_for_missing_thread(client, service_auth_headers):
    response = client.post(
        "/answer",
        json={"thread_id": "missing", "answers": {"q": "a"}},
        headers=service_auth_headers,
    )

    assert response.status_code == 404


def test_answer_returns_409_for_idle_session(client, service_auth_headers):
    server_simple._team_identity_by_thread["idle"] = (
        server_simple._ORG_ID,
        server_simple._TEAM_NODE_ID,
    )
    server_simple._active_sessions["idle"] = _session("idle")

    response = client.post(
        "/answer",
        json={"thread_id": "idle", "answers": {"q": "a"}},
        headers=service_auth_headers,
    )

    assert response.status_code == 409


def test_answer_returns_409_for_running_session_without_pending_question(
    client, service_auth_headers
):
    server_simple._team_identity_by_thread["running"] = (
        server_simple._ORG_ID,
        server_simple._TEAM_NODE_ID,
    )
    server_simple._active_sessions["running"] = _session("running", is_running=True)

    response = client.post(
        "/answer",
        json={"thread_id": "running", "answers": {"q": "a"}},
        headers=service_auth_headers,
    )

    assert response.status_code == 409


def test_answer_does_not_translate_unrelated_runtime_error(client, service_auth_headers):
    class FailingSession:
        is_running = True

        async def provide_answer(self, answers):
            raise RuntimeError("storage failure: No pending question index is corrupt")

    server_simple._team_identity_by_thread["failing"] = (
        server_simple._ORG_ID,
        server_simple._TEAM_NODE_ID,
    )
    server_simple._active_sessions["failing"] = FailingSession()

    with pytest.raises(RuntimeError, match="storage failure"):
        client.post(
            "/answer",
            json={"thread_id": "failing", "answers": {"q": "a"}},
            headers=service_auth_headers,
        )


def test_answer_delivers_to_running_session_with_pending_question(
    client, service_auth_headers
):
    session = _session("pending", is_running=True)
    session._pending_answer_event = asyncio.Event()
    session._pending_answer = None
    server_simple._team_identity_by_thread["pending"] = (
        server_simple._ORG_ID,
        server_simple._TEAM_NODE_ID,
    )
    server_simple._active_sessions["pending"] = session
    answers = {"question": "answer"}

    response = client.post(
        "/answer",
        json={"thread_id": "pending", "answers": answers},
        headers=service_auth_headers,
    )

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "thread_id": "pending"}
    assert session._pending_answer == answers
    assert session._pending_answer_event.is_set()
