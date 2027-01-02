"""Background turn timeout must finalize runs and emit SSE error (not hang running)."""

import asyncio
from unittest.mock import MagicMock

import pytest
import server_simple


class _StubSession:
    is_running = False
    session_id = "sess-timeout"
    _was_interrupted = False
    client = object()
    stopped = False

    async def cleanup(self):
        self.stopped = True  # pragma: allowlist secret

    async def execute(self, prompt, images=None):
        await asyncio.sleep(10)
        yield MagicMock(
            type="result",
            data={"text": "never", "success": True},  # pragma: allowlist secret
        )


def test_turn_timeout_finalizes_run_and_emits_error(monkeypatch):
    pytest.importorskip("claude_agent_sdk")
    monkeypatch.setenv("AGENT_TIMEOUT_SECONDS", "1")
    monkeypatch.setenv("AGENT_TURN_TIMEOUT_GRACE_SECONDS", "1")

    finalized = {}

    def fake_finalize(**kwargs):
        finalized.update(kwargs)

    sessions = []

    async def fake_start(thread_id, team_config, resume):
        sessions.append((_StubSession(), resume))
        return sessions[-1][0]

    monkeypatch.setattr(server_simple, "finalize_investigation", fake_finalize)
    monkeypatch.setattr(server_simple, "_start_interactive_session", fake_start)
    monkeypatch.setattr(server_simple, "_create_agent_run", lambda *a, **k: "run-tmo")
    monkeypatch.setattr(server_simple, "_flush_thoughts", lambda *a, **k: None)
    monkeypatch.setattr(server_simple, "_persist_tool_call", lambda *a, **k: None)
    monkeypatch.setattr(server_simple, "_persist_sdk_session_id", lambda *a, **k: None)

    thread_id = "thread-turn-timeout"
    events = []

    async def run_bg():
        msg_q: asyncio.Queue = asyncio.Queue()
        resp_q: asyncio.Queue = asyncio.Queue()
        server_simple._message_queues[thread_id] = msg_q
        server_simple._response_queues[thread_id] = resp_q
        server_simple._run_id_by_thread[thread_id] = "run-tmo"
        bg = asyncio.create_task(server_simple.agent_background_task(thread_id))
        for _ in range(2):
            await msg_q.put({"prompt": "slow", "original_prompt": "slow"})
            while (event := await asyncio.wait_for(resp_q.get(), timeout=10)) is not None:
                events.append(event)
        await msg_q.put(None)
        await asyncio.wait_for(bg, timeout=10)

    asyncio.run(run_bg())

    assert finalized.get("run_status") == "timeout"
    assert finalized.get("success") is False
    error_events = [
        e for e in events if isinstance(e, dict) and e.get("event") == "error"
    ]
    assert error_events
    assert error_events[0]["data"].get("message")

    # The hung session is stopped, and the next message resumes it in a new one.
    assert [resume for _, resume in sessions] == [None, "sess-timeout"]
    assert all(session.stopped for session, _ in sessions)


def test_a_discarded_session_is_not_resumed(monkeypatch):
    resumed, stubs = [], []

    async def fake_start(thread_id, team_config, resume):
        resumed.append(resume)
        stubs.append(_StubSession())
        return stubs[-1]

    async def execute(self, prompt, images=None):
        self.discarded, self.session_id = prompt == "bad", None
        yield MagicMock(type="result", data={"text": prompt, "success": True})  # pragma: allowlist secret

    monkeypatch.setattr(_StubSession, "execute", execute)
    monkeypatch.setattr(server_simple, "finalize_investigation", lambda **kwargs: None)
    monkeypatch.setattr(server_simple, "_start_interactive_session", fake_start)
    monkeypatch.setattr(server_simple, "_create_agent_run", lambda *a, **k: None)

    async def run_bg():
        thread_id = "thread-discarded"
        prompts, answers = asyncio.Queue(), asyncio.Queue()
        server_simple._message_queues[thread_id] = prompts
        server_simple._response_queues[thread_id] = answers
        for prompt in ("good", "bad", "next"):
            await prompts.put({"prompt": prompt})
        await prompts.put(None)
        await asyncio.wait_for(
            server_simple.agent_background_task(thread_id, resume_session_id="old"), 10
        )

    asyncio.run(run_bg())
    assert resumed == ["old", None]
    assert all(session.stopped for session in stubs)


def test_a_sandbox_replaces_a_discarded_session(monkeypatch):
    import sandbox_server

    class Session(_StubSession):
        discarded = False

        async def start(self):
            pass

    monkeypatch.setattr(sandbox_server, "create_agent_session", lambda *a: Session())
    monkeypatch.setattr(sandbox_server, "_team_config_loaded", True)  # pragma: allowlist secret
    monkeypatch.setattr(sandbox_server, "_sessions", {})

    async def scenario():
        first = await sandbox_server.get_or_create_session("t")
        assert await sandbox_server.get_or_create_session("t") is first
        first.discarded = True  # pragma: allowlist secret
        second = await sandbox_server.get_or_create_session("t")
        assert second is not first and first.stopped and not second.stopped

    asyncio.run(scenario())
