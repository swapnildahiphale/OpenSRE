"""Keeps the CLI from attaching files when it compacts a conversation.

After a compaction the CLI reads the files used last again and attaches them itself, so
they would reach the model without the label that the PostToolUse hook adds. Only a rule
that denies reading stops it. The rule also blocks tools, so it is set while a compaction
runs, and the tool calls of the other agents wait for that time.
"""

import asyncio
import logging
import shutil
from pathlib import Path
from typing import Awaitable, Callable, Optional, Set

logger = logging.getLogger(__name__)

_DENY_READS = {"permissions": {"deny": ["Read(//**)"]}}
_NO_RULE = {"permissions": None}

# Shorter than the timeout of the PreToolUse hook: the CLI runs the tool after that.
MAX_WAIT_SECONDS = 300


class CompactionGuard:
    def __init__(self, apply_settings: Callable[[dict], Awaitable], plans_dir: Path):
        self._apply_settings = apply_settings
        self._plans_dir = plans_dir
        self._lock = asyncio.Lock()
        self._running = 0
        self._readable = asyncio.Event()
        self._readable.set()
        self._subagents: Set[str] = set()
        self._waiting: Set[str] = set()

    async def compaction_started(self) -> bool:
        """False if the compaction must not run, because the files cannot be kept out."""
        async with self._lock:
            self._readable.clear()
            try:
                # Plan mode is off, so a plan here was not written by the CLI. It would
                # attach that too, and it does not check the rule for it.
                shutil.rmtree(self._plans_dir, ignore_errors=True)  # pragma: allowlist secret
                if self._plans_dir.exists():
                    raise OSError(f"{self._plans_dir} cannot be removed")
                await self._apply_settings(_DENY_READS)
            except Exception:
                logger.exception("Compaction refused: could not keep files out of it")
                if not self._running:
                    await self._lift()
                return False
            self._running += 1
            return True  # pragma: allowlist secret

    async def compaction_ended(self) -> None:
        async with self._lock:
            self._running = max(0, self._running - 1)
            if not self._running:
                await self._lift()

    async def turn_started(self) -> None:
        """Nothing runs between turns, so a rule that is still set is a leftover."""
        self._subagents.clear()
        await self._reset()

    def agent_started(self, agent_id: str) -> None:
        self._subagents.add(agent_id)

    def agent_stopped(self, agent_id: Optional[str]) -> None:
        self._subagents.discard(agent_id or "")

    async def refusal(self, agent_id: Optional[str]) -> Optional[str]:
        """Why a tool call cannot run now, or None. Waits while a compaction runs."""
        if self._readable.is_set():
            return None
        agent = agent_id or ""
        self._waiting.add(agent)
        try:
            # The CLI does not report a compaction that failed. An agent that calls a tool
            # is not compacting, and the root waits for its sub-agents.
            if self._waiting >= (self._subagents or {""}):
                await self._reset()
            async with asyncio.timeout(MAX_WAIT_SECONDS):
                await self._readable.wait()
            return None
        except TimeoutError:
            return (
                "Tools are paused while the conversation of another agent is summarized, "
                "and that did not finish in time. Try again later."
            )
        finally:
            self._waiting.discard(agent)

    async def _reset(self) -> None:
        async with self._lock:
            if not self._readable.is_set():
                self._running = 0
                await self._lift()

    async def _lift(self) -> None:
        try:
            await self._apply_settings(_NO_RULE)
        except Exception:
            # Tools stay refused, and the next call or turn tries again.
            logger.exception("Could not allow reading again after a compaction")
            return
        self._readable.set()
