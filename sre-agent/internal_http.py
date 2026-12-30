"""Helpers for authenticated calls to config-service."""

from __future__ import annotations

import os
import time

import httpx
import jwt
from runtime_secrets import describe_unusable_secret, get_secret

_SERVICE_NAME = "sre-agent"
_SERVICE_TOKEN_AUDIENCE = "opensre-config-service-internal"
_SERVICE_TOKEN_TTL_SECONDS = 60
# A minted team token is read-only and has to outlive one agent session.
SESSION_TEAM_TOKEN_TTL_SECONDS = 24 * 60 * 60


def _internal_secret() -> str:
    secret = get_secret("INTERNAL_SERVICE_SECRET")
    if not secret:
        raise RuntimeError(describe_unusable_secret("INTERNAL_SERVICE_SECRET"))
    return secret


def internal_service_headers() -> dict[str, str]:
    """Headers for internal routes that are not scoped to one org."""
    return {"X-Internal-Service": _internal_secret()}


def org_service_headers(org_id: str) -> dict[str, str]:
    """Headers carrying a short-lived token that is valid for ``org_id`` only."""
    now = int(time.time())
    token = jwt.encode(
        {
            "iss": _SERVICE_NAME,
            "aud": _SERVICE_TOKEN_AUDIENCE,
            "org_id": org_id,
            "iat": now,
            "exp": now + _SERVICE_TOKEN_TTL_SECONDS,
        },
        _internal_secret(),
        algorithm="HS256",
    )
    return {"X-Internal-Service": token}


def mint_team_token(
    org_id: str,
    team_node_id: str,
    *,
    ttl_seconds: int = SESSION_TEAM_TOKEN_TTL_SECONDS,
) -> str:
    """Get a read-only team token from config-service. Raises on failure."""
    base_url = os.getenv("CONFIG_SERVICE_URL", "http://config-service:8080")
    response = httpx.post(
        f"{base_url.rstrip('/')}/api/v1/internal/team-tokens",
        headers=org_service_headers(org_id),
        json={
            "org_id": org_id,
            "team_node_id": team_node_id,
            "ttl_seconds": ttl_seconds,
        },
        timeout=5.0,
    )
    response.raise_for_status()
    return response.json()["token"]
