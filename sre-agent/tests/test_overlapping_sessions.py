"""Investigations that overlap must each use their own team's token."""

import asyncio
import os

import pytest
import server_simple
from fastapi import HTTPException


class _Session:
    client = None
    session_id = None


def test_each_session_gets_its_own_team_token(monkeypatch):
    monkeypatch.setenv("CONFIG_SERVICE_URL", "http://config:8080")
    monkeypatch.delenv("TEAM_TOKEN", raising=False)
    loaded, started = [], {}
    both_started = asyncio.Event()

    def load(token):
        loaded.append(token)
        raise RuntimeError("no config")

    async def start(thread_id, team_config, resume, env=None):
        started[thread_id] = env["TEAM_TOKEN"]
        if len(started) == 2:
            both_started.set()
        await asyncio.wait_for(both_started.wait(), 5)
        assert "TEAM_TOKEN" not in os.environ
        return _Session()

    monkeypatch.setattr("config.load_team_config", load)
    monkeypatch.setattr(server_simple, "_start_interactive_session", start)

    async def run():
        tasks = []
        for thread in ("a", "b"):
            server_simple._team_token_by_thread[thread] = f"token-{thread}"
            server_simple._message_queues[thread] = asyncio.Queue()
            server_simple._response_queues[thread] = asyncio.Queue()
            server_simple._message_queues[thread].put_nowait(None)
            tasks.append(server_simple.agent_background_task(thread))
        await asyncio.gather(*tasks)

    try:
        asyncio.run(run())
    finally:
        server_simple._team_token_by_thread.clear()
    assert started == {"a": "token-a", "b": "token-b"}
    assert sorted(loaded) == ["token-a", "token-b"]


def test_session_env_reaches_the_cli_options():
    from agent import InteractiveAgentSession

    session = InteractiveAgentSession("t-env", env={"TEAM_TOKEN": "mine"})
    session._build_options()
    assert session.options.env["TEAM_TOKEN"] == "mine"


def test_sandbox_mode_stops_with_a_clear_error_without_a_team_token(monkeypatch):
    monkeypatch.setenv("JWT_SECRET", "unit-test-jwt-secret-0123456789abcdef")
    monkeypatch.setenv("INVESTIGATE_AUTH_TOKEN", "unit-test-investigate-token-0123456789")
    monkeypatch.setattr("kubernetes.config.load_incluster_config", lambda: None)
    import server

    def refuse(*_):
        raise RuntimeError("connection refused")

    monkeypatch.setattr(server, "mint_team_token", refuse)
    with pytest.raises(HTTPException) as error:
        asyncio.run(server._mint_team_token("acme", "t1"))
    assert error.value.status_code == 503
    assert "CONFIG_SERVICE_URL" in error.value.detail
