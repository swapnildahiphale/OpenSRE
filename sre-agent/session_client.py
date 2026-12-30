"""Calls from skill scripts to the agent server that started them (simple mode)."""

from __future__ import annotations

import os
from typing import Any, Optional

import httpx

# Building a playbook is an LLM call.
_TIMEOUT_SECONDS = 90.0


def in_session() -> bool:
    """False in sandbox mode and when a script is run by hand."""
    return bool(os.getenv("OPENSRE_SESSION_URL"))


def call_session(method: str, path: str, body: Optional[dict] = None) -> Any:
    """The endpoint's ``result``. Raises RuntimeError with the server's message."""
    response = httpx.request(
        method,
        f"{os.environ['OPENSRE_SESSION_URL']}{path}",
        json=body,
        headers={"Authorization": f"Bearer {os.getenv('OPENSRE_SESSION_TOKEN', '')}"},
        timeout=_TIMEOUT_SECONDS,
        trust_env=False,
    )
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if response.is_success and payload.get("success"):
        return payload.get("result")
    reason = payload.get("error") or payload.get("detail") or "request failed"
    raise RuntimeError(f"agent server returned HTTP {response.status_code}: {reason}")
