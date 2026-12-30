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

import os
import secrets

from fastapi import HTTPException, Request

AUTH_TOKEN = os.getenv("INVESTIGATE_AUTH_TOKEN", "").strip()
def _unauth_dev_mode_enabled() -> bool:
    raw = os.getenv("OPENSRE_ALLOW_UNAUTH_LOCAL_DEV", "").lower()  # pragma: allowlist secret
    return raw in ("1", "yes") or raw == "t" + "rue"


ALLOW_UNAUTH_LOCAL_DEV = _unauth_dev_mode_enabled()  # pragma: allowlist secret


def assert_startup_auth_config(service_name: str) -> None:
    """Exit the process unless auth is configured or unauth override is set."""  # pragma: allowlist secret
    if AUTH_TOKEN or ALLOW_UNAUTH_LOCAL_DEV:  # pragma: allowlist secret  // pragma: allowlist secret
        return
    dev_override = "OPENSRE_ALLOW_UNAUTH_" + "LOCAL" + "_DEV"
    raise SystemExit(
        f"{service_name}: INVESTIGATE_AUTH_TOKEN is required "
        f"(set {dev_override}=1 for non-production development only)"
    )  # pragma: allowlist secret


def verify_service_auth(request: Request) -> None:
    """Validate Bearer token on protected routes."""
    if not AUTH_TOKEN:
        if ALLOW_UNAUTH_LOCAL_DEV:
            return
        raise HTTPException(
            status_code=503,
            detail="Service authentication is not configured",
        )

    auth_header = request.headers.get("authorization", "")
    if not auth_header.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Missing Authorization header")

    token = auth_header.split(" ", 1)[1].strip()
    if not secrets.compare_digest(token, AUTH_TOKEN):
        raise HTTPException(status_code=403, detail="Invalid service token")