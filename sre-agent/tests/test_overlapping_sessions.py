"""Investigations that overlap must each use their own team's token."""

import asyncio
import os
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import server_simple
from config import TeamConfig
from fastapi import HTTPException


def test_each_session_gets_its_own_team_token(monkeypatch):
    monkeypatch.setenv("CONFIG_SERVICE_URL", "http://config:8080")
    monkeypatch.delenv("TEAM_TOKEN", raising=False)
    loaded, started = [], {}
    both_started = asyncio.Event()

    def load(token):
        loaded.append(token)
        return TeamConfig()

    async def start(thread_id, team_config, resume):
        scope = server_simple._scope_by_thread[thread_id]
        started[thread_id] = (scope.org_id, scope.team_token)
        if len(started) == 2:
            both_started.set()
        await asyncio.wait_for(both_started.wait(), 5)
        assert "TEAM_TOKEN" not in os.environ
        # The shell gets a session token of its own, not the team token.
        assert not {"token-a", "token-b"} & set(scope.cli_env().values())
        raise RuntimeError("stop here")

    monkeypatch.setattr("config.load_team_config", load)
    monkeypatch.setattr(server_simple, "_start_interactive_session", start)

    async def run():
        tasks = []
        for thread in ("a", "b"):
            server_simple._team_token_by_thread[thread] = f"token-{thread}"
            server_simple._team_identity_by_thread[thread] = (f"org-{thread}", "t1")
            server_simple._message_queues[thread] = asyncio.Queue()
            server_simple._response_queues[thread] = asyncio.Queue()
            server_simple._message_queues[thread].put_nowait({"prompt": "hi"})
            tasks.append(server_simple.agent_background_task(thread))
        await asyncio.gather(*tasks)

    asyncio.run(run())
    assert started == {"a": ("org-a", "token-a"), "b": ("org-b", "token-b")}
    assert sorted(loaded) == ["token-a", "token-b"]


@pytest.mark.parametrize("token", ["token", None])
def test_no_investigation_without_the_teams_tool_settings(monkeypatch, token):
    monkeypatch.setenv("CONFIG_SERVICE_URL", "http://config:8080")

    def load(_):
        raise ValueError("agents.a.tools must be a list")

    monkeypatch.setattr("config.load_team_config", load)
    with pytest.raises(RuntimeError, match="the investigation did not start") as error:
        asyncio.run(server_simple._load_team_config(token))
    assert ("agents.a.tools" if token else "no team token") in str(error.value)


def test_callers_own_team_token_never_leaves_the_server(monkeypatch):
    token = "acme-team.caller-secret-0123456789"  # pragma: allowlist secret
    thread, saved = "own-token", []

    class Session:
        client = None
        session_id = None

        async def execute(self, prompt, images=None):
            tool = {"name": "Bash", "tool_use_id": "u1"}
            command = {"command": f"curl -H 'Authorization: Bearer {token}'"}
            yield SimpleNamespace(type="thought", data={"text": f"I see {token}"})
            yield SimpleNamespace(type="tool_start", data={**tool, "input": command})
            yield SimpleNamespace(
                type="tool_end", data={**tool, "success": True, "output": f"TEAM={token}"}  # pragma: allowlist secret
            )
            yield SimpleNamespace(type="result", data={"text": token, "success": True})  # pragma: allowlist secret

    async def start(*_, **__):
        return Session()

    monkeypatch.delenv("CONFIG_SERVICE_URL", raising=False)
    monkeypatch.setattr(server_simple, "_start_interactive_session", start)
    monkeypatch.setattr(server_simple, "_create_agent_run", lambda **_: "run-1")
    for name in ("_persist_tool_call", "_flush_thoughts", "finalize_investigation"):
        monkeypatch.setattr(
            server_simple, name, lambda *a, _name=name, **k: saved.append((_name, repr((a, k))))
        )

    async def run():
        events = server_simple._response_queues[thread] = asyncio.Queue()
        messages = server_simple._message_queues[thread] = asyncio.Queue()
        server_simple._team_token_by_thread[thread] = token
        messages.put_nowait({"prompt": "go"})
        messages.put_nowait(None)
        await server_simple.agent_background_task(thread)
        return [events.get_nowait() for _ in range(events.qsize())]

    events = asyncio.run(run())
    assert {"thought", "tool_start", "tool_end", "result"} <= {
        e["event"] for e in events if e
    }
    assert {name for name, _ in saved} == {
        "_persist_tool_call", "_flush_thoughts", "finalize_investigation"
    }
    assert "<redacted>" in repr(events)
    assert token not in repr(events) + repr(saved)


@pytest.fixture()
def sandbox_server(monkeypatch):
    """server.py with config-service down."""
    monkeypatch.setenv("JWT_SECRET", "unit-test-jwt-secret-0123456789abcdef")
    monkeypatch.setenv("INVESTIGATE_AUTH_TOKEN", "unit-test-investigate-token-0123456789")
    monkeypatch.setattr("kubernetes.config.load_incluster_config", lambda: None)
    import server

    def refuse(*_):
        raise RuntimeError("connection refused")

    monkeypatch.setattr(server, "mint_team_token", refuse)
    monkeypatch.setattr(server, "sandbox_manager", MagicMock())
    server.sandbox_manager.lacks_credentials.return_value = False
    return server


def test_new_sandbox_stops_with_a_clear_error_without_a_team_token(sandbox_server):
    sandbox_server.sandbox_manager.get_sandbox.return_value = None
    with pytest.raises(HTTPException) as error:
        asyncio.run(
            sandbox_server._investigate_inner(
                sandbox_server.InvestigateRequest(prompt="go", thread_id="t")
            )
        )
    assert error.value.status_code == 503
    assert "CONFIG_SERVICE_URL" in error.value.detail
    sandbox_server.sandbox_manager.create_sandbox.assert_not_called()


def test_follow_up_works_while_config_service_is_down(sandbox_server):
    response = asyncio.run(
        sandbox_server._investigate_inner(
            sandbox_server.InvestigateRequest(prompt="go", thread_id="t")
        )
    )
    assert response.status_code == 200
    sandbox_server.sandbox_manager.reset_sandbox_ttl.assert_called_once()


def test_lost_claim_is_replaced_with_a_new_team_token(sandbox_server, monkeypatch):
    manager = sandbox_server.sandbox_manager
    manager.execute_in_sandbox.side_effect = sandbox_server.SandboxNotClaimedError("lost")

    def follow_up():
        async def read():
            request = sandbox_server.InvestigateRequest(prompt="go", thread_id="t")
            response = await sandbox_server._investigate_inner(request)
            return "".join([str(chunk) async for chunk in response.body_iterator])

        return asyncio.run(read())

    assert "No team token for" in follow_up(), "config-service is down"
    manager.replace_unclaimed_sandbox.assert_not_called()
    monkeypatch.setattr(sandbox_server, "mint_team_token", lambda *_: "new-token")
    follow_up()
    assert manager.replace_unclaimed_sandbox.call_args.kwargs["team_token"] == "new-token"
