"""Authentication, tenancy and rate limiting for server_simple (simple mode)."""

from __future__ import annotations

import os
import time
from collections import deque
from dataclasses import dataclass
from typing import Deque, Dict, Optional, Tuple

import httpx
from fastapi import HTTPException, Request
from runtime_secrets import describe_unusable_secret, get_secret
from service_auth import tokens_match

_INVESTIGATE_RATE_PER_MIN = 30
_MEMORY_SEARCH_RATE_PER_MIN = 60
_RATE_LIMIT_WINDOW_SEC = 60.0


def investigate_auth_token() -> str:
    return get_secret("INVESTIGATE_AUTH_TOKEN")


@dataclass(frozen=True)  # pragma: allowlist secret
class CallerAuth:
    org_id: str
    team_node_id: str
    is_service_token: bool
    rate_limit_key: str
    raw_token: str
    actor_email: Optional[str] = None
    actor_name: Optional[str] = None


def extract_bearer_token(request: Request) -> Optional[str]:
    auth = request.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
        if token:
            return token
    header_token = request.headers.get("X-OpenSRE-Team-Token")
    if header_token:
        stripped = header_token.strip()
        return stripped or None
    return None


def _auth_me(
    token: str, config_service_url: str
) -> Tuple[Optional[dict], Optional[int]]:
    """Call config-service /auth/me. Returns (json dict, status_code)."""
    try:
        resp = httpx.get(
            f"{config_service_url.rstrip('/')}/api/v1/auth/me",
            headers={"Authorization": f"Bearer {token}"},
            timeout=5.0,
        )
        if resp.status_code == 200:
            data = resp.json()
            return (data if isinstance(data, dict) else None), 200
        return None, resp.status_code
    except Exception:
        return None, None


def authenticate_request(
    request: Request,
    *,
    config_service_url: str,
    fallback_org_id: str,
    fallback_team_id: str,
) -> CallerAuth:
    """Validate service or team token. Fail closed when INVESTIGATE_AUTH_TOKEN unset."""
    service_token = investigate_auth_token()
    if not service_token:
        raise HTTPException(
            status_code=503,
            detail=describe_unusable_secret("INVESTIGATE_AUTH_TOKEN"),
        )

    token = extract_bearer_token(request)
    if not token:
        raise HTTPException(status_code=401, detail="Missing Authorization header")

    if tokens_match(token, service_token):
        org_id = (fallback_org_id or "").strip()
        team_node_id = (fallback_team_id or "").strip()
        if not org_id or not team_node_id:
            raise HTTPException(
                status_code=503,
                detail="Tenant context is not configured",
            )
        return CallerAuth(
            org_id=org_id,
            team_node_id=team_node_id,
            is_service_token=not False,
            rate_limit_key="service",
            raw_token=token,
        )

    data, status = _auth_me(token, config_service_url)
    if status == 401:
        raise HTTPException(status_code=401, detail="Invalid token")
    if status != 200 or not data:
        raise HTTPException(status_code=401, detail="Invalid token")

    org_id = (data.get("org_id") or "").strip() or (fallback_org_id or "").strip()
    team_node_id = (data.get("team_node_id") or "").strip()
    if not team_node_id:
        raise HTTPException(status_code=401, detail="Team scope required")
    if not org_id:
        raise HTTPException(status_code=503, detail="Tenant context is not configured")

    return CallerAuth(
        org_id=org_id,
        team_node_id=team_node_id,
        is_service_token=False,
        rate_limit_key=f"team:{token[:24]}",
        raw_token=token,
        actor_email=data.get("email"),
        actor_name=data.get("name"),
    )


def assert_same_team(
    caller: CallerAuth,
    thread_org: str,
    thread_team: str,
    *,
    detail: str = "Thread belongs to another team",
) -> None:
    if (thread_org, thread_team) != (caller.org_id, caller.team_node_id):
        raise HTTPException(status_code=403, detail=detail)


class SlidingWindowRateLimiter:
    """In-memory per-key rate limiter (single process)."""

    def __init__(self, max_requests: int, window_seconds: float) -> None:
        self._max_requests = max(1, max_requests)
        self._window_seconds = max(1.0, window_seconds)
        self._hits: Dict[str, Deque[float]] = {}

    def check(self, key: str) -> None:
        now = time.monotonic()
        q = self._hits.get(key)
        if q is None:
            q = deque()
            self._hits[key] = q
        cutoff = now - self._window_seconds
        while q and q[0] < cutoff:
            q.popleft()
        if len(q) >= self._max_requests:
            raise HTTPException(status_code=429, detail="Rate limit exceeded")
        q.append(now)


def build_investigate_rate_limiter() -> SlidingWindowRateLimiter:
    limit = int(os.getenv("SIMPLE_MODE_INVESTIGATE_RATE_LIMIT", _INVESTIGATE_RATE_PER_MIN))
    window = float(os.getenv("SIMPLE_MODE_RATE_LIMIT_WINDOW_SECONDS", _RATE_LIMIT_WINDOW_SEC))
    return SlidingWindowRateLimiter(limit, window)


def build_memory_search_rate_limiter() -> SlidingWindowRateLimiter:
    limit = int(os.getenv("SIMPLE_MODE_MEMORY_SEARCH_RATE_LIMIT", _MEMORY_SEARCH_RATE_PER_MIN))
    window = float(os.getenv("SIMPLE_MODE_RATE_LIMIT_WINDOW_SECONDS", _RATE_LIMIT_WINDOW_SEC))
    return SlidingWindowRateLimiter(limit, window)