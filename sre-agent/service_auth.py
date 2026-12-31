# Copyright 2026 OpenSRE, Inc.
#
# Licensed under the Business Source License 1.1 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/opensre/opensre/blob/main/LICENSE-ENTERPRISE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Shared service-to-service Bearer auth (INVESTIGATE_AUTH_TOKEN)."""

from __future__ import annotations

import logging
import os
import secrets

from fastapi import HTTPException, Request
from runtime_secrets import is_placeholder_secret

logger = logging.getLogger(__name__)

MIN_TOKEN_LENGTH = 32

AUTH_TOKEN = os.getenv("INVESTIGATE_AUTH_TOKEN", "").strip()
_DEV_OVERRIDE = "OPENSRE_ALLOW_UNAUTH_LOCAL_DEV"  # pragma: allowlist secret
_TRUTHY = ("1", "true", "yes")  # pragma: allowlist secret
ALLOW_UNAUTH = os.getenv(_DEV_OVERRIDE, "").strip().lower() in _TRUTHY


def tokens_match(presented: str, expected: str) -> bool:
    """Constant-time comparison; compare_digest raises on non-ASCII str input."""
    return secrets.compare_digest(presented.encode(), expected.encode())


def bearer_token(request: Request) -> str:
    """Return the request's Bearer token, or raise 401."""
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(status_code=401, detail="Missing Authorization header")
    return token


def reject_weak_token(service_name: str, token: str) -> None:
    """Exit if the shared service token is weak enough to guess."""
    if len(token) < MIN_TOKEN_LENGTH:
        raise SystemExit(
            f"{service_name}: INVESTIGATE_AUTH_TOKEN must be at least "
            f"{MIN_TOKEN_LENGTH} characters (generate one with: openssl rand -hex 32)"
        )
    if is_placeholder_secret(token):
        raise SystemExit(
            f"{service_name}: INVESTIGATE_AUTH_TOKEN is a value published in the "
            "OpenSRE repository (generate one with: openssl rand -hex 32)"
        )


def assert_startup_auth_config(service_name: str) -> None:
    """Exit unless a strong token is configured or the dev override is set."""
    if AUTH_TOKEN:
        reject_weak_token(service_name, AUTH_TOKEN)
        return
    if ALLOW_UNAUTH:
        logger.warning("%s: running WITHOUT authentication", service_name)
        return
    raise SystemExit(
        f"{service_name}: INVESTIGATE_AUTH_TOKEN is required "
        f"(set {_DEV_OVERRIDE}=1 for non-production development only)"
    )


def verify_service_auth(request: Request) -> None:
    """Validate the shared service token on protected routes."""
    if not AUTH_TOKEN:
        if ALLOW_UNAUTH:
            return
        raise HTTPException(
            status_code=503,
            detail="Service authentication is not configured",
        )
    if not tokens_match(bearer_token(request), AUTH_TOKEN):
        raise HTTPException(status_code=403, detail="Invalid service token")
