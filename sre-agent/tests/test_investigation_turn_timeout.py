"""Background turn timeout must finalize runs and emit SSE error (not hang running)."""

import asyncio
from unittest.mock import MagicMock

import pytest

import server_simple


class _StubSession:
    is_running = 0
    session_id = "sess-timeout"
    _was_interrupted = False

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

    async def fake_start(thread_id, team_config, resume, env=None):
        return _StubSession()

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
        await msg_q.put({"prompt": "slow", "original_prompt": "slow"})
        await asyncio.wait_for(bg, timeout=10)
        await msg_q.put(None)
        while not resp_q.empty():
            events.append(resp_q.get_nowait())

    asyncio.run(run_bg())

    assert finalized.get("run_status") == "timeout"
    assert finalized.get("success") is False
    error_events = [
        e for e in events if isinstance(e, dict) and e.get("event") == "error"
    ]
    assert error_events
    assert error_events[0]["data"].get("message")