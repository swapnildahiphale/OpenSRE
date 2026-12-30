"""Authentication, tenancy and rate limiting for server_simple (simple mode)."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Deque, Dict, Optional, Tuple

import httpx
from fastapi import HTTPException, Request
from runtime_secrets import describe_unusable_secret, get_secret
from service_auth import tokens_match

logger = logging.getLogger(__name__)

_INVESTIGATE_RATE_PER_MIN = 30
_MEMORY_SEARCH_RATE_PER_MIN = 60
_MESSAGE_RATE_PER_MIN = 60
_FAILED_LOGINS_PER_MIN = 30
_MAX_CONCURRENT_INVESTIGATIONS = 10
_RATE_LIMIT_WINDOW_SEC = 60.0

# A revoked team token keeps working for at most this long.
_AUTH_CACHE_TTL_SEC = 30.0
_KNOWN_GOOD_TTL_SEC = 3600.0  # pragma: allowlist secret
_MAX_CACHED_TOKENS = 10_000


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


class _TokenCache:
    """Expiring map keyed by token digest, so tokens are not kept in memory here."""

    def __init__(self, ttl_seconds: float) -> None:
        self._ttl = ttl_seconds
        self._entries: Dict[str, Tuple[float, object]] = {}
        self._lock = threading.Lock()

    def get(self, token: str):
        with self._lock:
            entry = self._entries.get(_token_digest(token))
        return entry[1] if entry and entry[0] > time.monotonic() else None

    def put(self, token: str, value: object) -> None:
        now = time.monotonic()
        with self._lock:
            if len(self._entries) >= _MAX_CACHED_TOKENS:
                self._entries = {k: e for k, e in self._entries.items() if e[0] > now}
            if len(self._entries) < _MAX_CACHED_TOKENS:
                self._entries[_token_digest(token)] = (now + self._ttl, value)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


def _token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


_auth_cache = _TokenCache(_AUTH_CACHE_TTL_SEC)
_known_good = _TokenCache(_KNOWN_GOOD_TTL_SEC)


def _auth_me(
    token: str, config_service_url: str
) -> Tuple[Optional[dict], Optional[int]]:
    """Call config-service /auth/me. Returns (json dict, status_code).

    Accepted and rejected tokens are cached briefly; outages are not.
    """
    cached = _auth_cache.get(token)
    if cached is not None:
        return cached
    try:
        resp = httpx.get(
            f"{config_service_url.rstrip('/')}/api/v1/auth/me",
            headers={"Authorization": f"Bearer {token}"},
            timeout=5.0,
        )
        data = resp.json() if resp.status_code == 200 else None
    except (httpx.HTTPError, ValueError) as e:
        logger.warning("[AUTH] config-service auth/me failed: %s", type(e).__name__)
        return None, None
    result = (data if isinstance(data, dict) else None), resp.status_code
    if resp.status_code in (200, 401, 403):
        _auth_cache.put(token, result)
    return result


def authenticate_request(
    request: Request,
    *,
    config_service_url: str,
    fallback_org_id: str,
    fallback_team_id: str,
) -> CallerAuth:
    """Validate service or team token. Fail closed when INVESTIGATE_AUTH_TOKEN unset.

    Blocking: call it from a worker thread.
    """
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
            is_service_token=True,  # pragma: allowlist secret
            rate_limit_key=team_key(org_id, team_node_id),
            raw_token=token,
        )

    client = request.client.host if request.client else "unknown"
    if not _known_good.get(token):
        _failed_logins.check(client)

    data, status = _auth_me(token, config_service_url)
    if status in (401, 403):
        _failed_logins.record(client, token)
        raise HTTPException(status_code=401, detail="Invalid token")
    if status != 200 or not data:
        raise HTTPException(
            status_code=503,
            detail="Cannot verify the token: config-service is unavailable",
            headers={"Retry-After": "5"},
        )
    _known_good.put(token, True)  # pragma: allowlist secret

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
        rate_limit_key=team_key(org_id, team_node_id),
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


def team_key(org_id: str, team_node_id: str) -> str:
    # JSON, because either ID may contain any separator.
    return json.dumps([org_id, team_node_id])


def _too_many_requests(detail: str, retry_after_seconds: float) -> HTTPException:
    return HTTPException(
        status_code=429,
        detail=detail,
        headers={"Retry-After": str(max(1, math.ceil(retry_after_seconds)))},
    )


class SlidingWindowRateLimiter:
    """In-memory per-key rate limiter (single process)."""

    def __init__(self, max_requests: int, window_seconds: float) -> None:
        self._max_requests = max(1, max_requests)
        self._window_seconds = max(1.0, window_seconds)
        self._hits: Dict[str, Deque[float]] = {}
        self._next_sweep = 0.0

    def check(self, key: str) -> None:
        now = time.monotonic()
        self._sweep(now)
        q = self._hits.setdefault(key, deque())  # pragma: allowlist secret
        cutoff = now - self._window_seconds
        while q and q[0] < cutoff:
            q.popleft()
        if len(q) >= self._max_requests:
            raise _too_many_requests(
                "Rate limit exceeded", q[0] + self._window_seconds - now
            )
        q.append(now)

    def _sweep(self, now: float) -> None:
        if now < self._next_sweep:
            return
        self._next_sweep = now + self._window_seconds
        cutoff = now - self._window_seconds
        self._hits = {k: q for k, q in self._hits.items() if q and q[-1] >= cutoff}


class FailedLoginLimiter:
    """Limits how many different bad tokens one client address may try.

    Users behind the web console share its address, so a token that was accepted
    recently skips this limit, and repeating one expired token counts once.
    """

    def __init__(self, max_tokens: int, window_seconds: float) -> None:
        self._max_tokens = max_tokens
        self._window_seconds = window_seconds
        self._failures: Dict[str, Dict[str, float]] = {}
        self._lock = threading.Lock()

    def check(self, client: str) -> None:
        now = time.monotonic()
        with self._lock:
            recent = self._recent(client, now)
            if len(recent) >= self._max_tokens:
                raise _too_many_requests(
                    "Too many failed sign-in attempts",
                    min(recent.values()) + self._window_seconds - now,
                )

    def record(self, client: str, token: str) -> None:
        now = time.monotonic()
        with self._lock:
            for known in list(self._failures):
                self._recent(known, now)
            self._failures.setdefault(client, {}).setdefault(_token_digest(token), now)  # pragma: allowlist secret

    def clear(self) -> None:
        with self._lock:
            self._failures.clear()

    def _recent(self, client: str, now: float) -> Dict[str, float]:
        cutoff = now - self._window_seconds
        recent = {
            digest: at
            for digest, at in self._failures.get(client, {}).items()
            if at >= cutoff
        }
        if recent:
            self._failures[client] = recent
        else:
            self._failures.pop(client, None)
        return recent


_failed_logins = FailedLoginLimiter(_FAILED_LOGINS_PER_MIN, _RATE_LIMIT_WINDOW_SEC)


class InvestigationSlots:
    """Caps how many threads of one team run a turn at the same time.

    A slot expires by itself, so a request that dies before its turn starts
    cannot hold one forever.
    """

    def __init__(self, max_per_team: int) -> None:
        self._max_per_team = max_per_team
        self._slots: Dict[str, Tuple[str, float]] = {}

    def acquire(self, thread_id: str, key: str, ttl_seconds: float) -> None:
        now = time.monotonic()
        self._slots = {t: s for t, s in self._slots.items() if s[1] > now}
        running = sum(1 for t, s in self._slots.items() if s[0] == key and t != thread_id)
        if running >= self._max_per_team:
            raise _too_many_requests(
                f"This team already has {running} investigations running", 30
            )
        self.hold(thread_id, key, ttl_seconds)

    def hold(self, thread_id: str, key: str, ttl_seconds: float) -> None:
        expires = time.monotonic() + ttl_seconds
        current = self._slots.get(thread_id)
        self._slots[thread_id] = (key, max(expires, current[1] if current else 0.0))

    def release(self, thread_id: str) -> None:
        self._slots.pop(thread_id, None)


def positive_number(name: str, default: float) -> float:  # pragma: allowlist secret
    """A positive number from the environment; the default when blank or invalid."""  # pragma: allowlist secret
    raw = os.getenv(name, "").strip()
    if not raw:
        return default  # pragma: allowlist secret
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if math.isfinite(value) and value > 0:
        return value
    logger.error("%s=%r is not a positive number; using %g", name, raw, default)  # pragma: allowlist secret
    return default  # pragma: allowlist secret


def _build_rate_limiter(name: str, default: int) -> SlidingWindowRateLimiter:  # pragma: allowlist secret
    window = positive_number(
        "SIMPLE_MODE_RATE_LIMIT_WINDOW_SECONDS", _RATE_LIMIT_WINDOW_SEC
    )
    return SlidingWindowRateLimiter(math.ceil(positive_number(name, default)), window)  # pragma: allowlist secret


def build_investigate_rate_limiter() -> SlidingWindowRateLimiter:
    return _build_rate_limiter(
        "SIMPLE_MODE_INVESTIGATE_RATE_LIMIT", _INVESTIGATE_RATE_PER_MIN
    )


def build_memory_search_rate_limiter() -> SlidingWindowRateLimiter:
    return _build_rate_limiter(
        "SIMPLE_MODE_MEMORY_SEARCH_RATE_LIMIT", _MEMORY_SEARCH_RATE_PER_MIN
    )


def build_message_rate_limiter() -> SlidingWindowRateLimiter:
    return _build_rate_limiter("SIMPLE_MODE_MESSAGE_RATE_LIMIT", _MESSAGE_RATE_PER_MIN)


def build_investigation_slots() -> InvestigationSlots:
    limit = positive_number(
        "SIMPLE_MODE_MAX_CONCURRENT_INVESTIGATIONS", _MAX_CONCURRENT_INVESTIGATIONS
    )
    return InvestigationSlots(math.ceil(limit))
