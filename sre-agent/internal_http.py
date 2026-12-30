"""Helpers for authenticated calls to config-service internal APIs."""

from __future__ import annotations

import os


def internal_service_headers(*, org_id: str | None = None) -> dict[str, str]:
    secret = os.getenv("INTERNAL_SERVICE_SECRET", "").strip()
    if not secret:
        raise RuntimeError("INTERNAL_SERVICE_SECRET is not configured")
    headers: dict[str, str] = {"X-Internal-Service": secret}
    if org_id:
        headers["X-Org-Id"] = org_id
    return headers