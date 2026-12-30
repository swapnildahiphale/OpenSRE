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

logger = logging.getLogger(__name__)

RECOMMENDED_TOKEN_LENGTH = 32

AUTH_TOKEN = os.getenv("INVESTIGATE_AUTH_TOKEN", "").strip()
ALLOW_UNAUTH_LOCAL_DEV = os.getenv(  # pragma: allowlist secret
    "OPENSRE_ALLOW_UNAUTH_LOCAL_DEV",  # pragma: allowlist secret
    "",  # pragma: allowlist secret
).strip().lower() in (  # pragma: allowlist secret
    "1",
    "true",  # pragma: allowlist secret
    "yes",
)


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


def assert_startup_auth_config(service_name: str) -> None:
    """Exit unless a token is configured or the dev override is set."""
    if AUTH_TOKEN:
        if len(AUTH_TOKEN) < RECOMMENDED_TOKEN_LENGTH:
            logger.warning(
                "%s: INVESTIGATE_AUTH_TOKEN is shorter than %d characters; "
                "generate a stronger one with: openssl rand -hex 32",
                service_name,
                RECOMMENDED_TOKEN_LENGTH,
            )
        return
    if ALLOW_UNAUTH_LOCAL_DEV:  # pragma: allowlist secret
        logger.warning("%s: running WITHOUT authentication", service_name)
        return
    raise SystemExit(
        f"{service_name}: INVESTIGATE_AUTH_TOKEN is required "
        "(set OPENSRE_ALLOW_UNAUTH_LOCAL_DEV=1 for non-production development only)"  # pragma: allowlist secret
    )


def verify_service_auth(request: Request) -> None:
    """Validate the shared service token on protected routes."""
    if not AUTH_TOKEN:
        if ALLOW_UNAUTH_LOCAL_DEV:
            return
        raise HTTPException(
            status_code=503,
            detail="Service authentication is not configured",
        )
    if not tokens_match(bearer_token(request), AUTH_TOKEN):
        raise HTTPException(status_code=403, detail="Invalid service token")
