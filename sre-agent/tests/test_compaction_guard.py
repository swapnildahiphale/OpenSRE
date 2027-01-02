"""When tools wait for a compaction, and when they work again."""

import asyncio

import compaction_guard
import pytest
from compaction_guard import CompactionGuard

DENY = {"permissions": {"deny": ["Read(//**)"]}}
ALLOW = {"permissions": None}


@pytest.fixture
def sent():
    return []


@pytest.fixture
def guard(sent, tmp_path, monkeypatch):
    monkeypatch.setattr(compaction_guard, "MAX_WAIT_SECONDS", 0.05)

    async def apply(settings):
        sent.append(settings)

    return CompactionGuard(apply, tmp_path / "plans")


def test_without_a_compaction_nothing_waits(guard, sent):
    async def scenario():
        await guard.turn_started()
        return await guard.refusal(None)

    assert asyncio.run(scenario()) is None
    assert sent == []


def test_other_agents_wait_until_the_last_compaction_ends(guard, sent):
    async def scenario():
        for agent in "abc":
            guard.agent_started(agent)
        assert await guard.compaction_started()
        assert await guard.compaction_started()
        call = asyncio.create_task(guard.refusal("c"))
        await guard.compaction_ended()
        await asyncio.sleep(0.01)
        assert not call.done() and sent == [DENY, DENY]
        await guard.compaction_ended()
        return await call

    assert asyncio.run(scenario()) is None
    assert sent == [DENY, DENY, ALLOW]


def test_a_call_is_refused_if_the_compaction_takes_too_long(guard, sent):
    async def scenario():
        guard.agent_started("a")
        guard.agent_started("b")
        await guard.compaction_started()
        return await guard.refusal("b")

    assert "Tools are paused" in asyncio.run(scenario())
    assert sent == [DENY]


@pytest.mark.parametrize("agents", [[], ["a"], ["a", "b"]])
def test_a_failed_compaction_is_over_when_every_agent_calls_a_tool(guard, sent, agents):
    async def scenario():
        for agent in agents:
            guard.agent_started(agent)
        await guard.compaction_started()
        return await asyncio.gather(*(guard.refusal(agent) for agent in agents or [None]))

    assert asyncio.run(scenario()) == [None] * max(1, len(agents))
    assert sent == [DENY, ALLOW]


def test_a_failed_compaction_is_over_in_the_next_turn(guard, sent):
    async def scenario():
        guard.agent_started("a")
        await guard.compaction_started()
        await guard.turn_started()
        return await guard.refusal(None)

    assert asyncio.run(scenario()) is None
    assert sent == [DENY, ALLOW]


def test_tools_stay_refused_while_reading_cannot_be_allowed(tmp_path, monkeypatch):
    monkeypatch.setattr(compaction_guard, "MAX_WAIT_SECONDS", 0.05)
    down = True  # pragma: allowlist secret

    async def apply(settings):
        if down and settings == ALLOW:
            raise OSError

    async def scenario():
        nonlocal down  # pragma: allowlist secret
        guard = CompactionGuard(apply, tmp_path / "plans")
        await guard.compaction_started()
        await guard.compaction_ended()
        first = await guard.refusal(None)
        down = False
        return first, await guard.refusal(None)

    first, second = asyncio.run(scenario())
    assert first and second is None


def test_a_plan_that_cannot_be_removed_stops_the_compaction(guard, sent, tmp_path):
    (tmp_path / "plans").symlink_to(tmp_path)
    assert asyncio.run(guard.compaction_started()) is False
    assert sent == [ALLOW]
