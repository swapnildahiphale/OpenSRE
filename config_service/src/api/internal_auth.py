"""Shared internal service-to-service authentication (fail-closed)."""

from __future__ import annotations

import os
import secrets

from fastapi import Depends, Header, HTTPException


def configured_internal_service_secret() -> str:
    return os.getenv("INTERNAL_SERVICE_SECRET", "").strip()


def verify_internal_service_header(header_value: str) -> None:
    configured = configured_internal_service_secret()
    if not configured:
        raise HTTPException(
            status_code=503,
            detail="Internal service authentication is not configured",
        )
    if not header_value:
        raise HTTPException(status_code=401, detail="Missing internal service header")
    if not secrets.compare_digest(header_value, configured):
        raise HTTPException(status_code=403, detail="Invalid internal service token")


def require_internal_service(
    x_internal_service: str = Header(  # pragma: allowlist secret
        default="", alias="X-Internal-Service"
    ),
) -> str:
    verify_internal_service_header(x_internal_service)
    return "internal_service"


def require_internal_org_scope(
    org_id: str,
    x_org_id: str = Header(default="", alias="X-Org-Id"),
    _service: str = Depends(require_internal_service),
) -> str:
    """Ensure the caller's org header matches the path org (credential reads)."""
    if not x_org_id:
        raise HTTPException(status_code=401, detail="Missing X-Org-Id header")
    if x_org_id != org_id:
        raise HTTPException(status_code=403, detail="Organization scope mismatch")
    return org_id


def internal_service_headers(*, org_id: str | None = None) -> dict[str, str]:
    """Build headers for outbound config-service internal API calls."""
    secret = configured_internal_service_secret()
    if not secret:
        raise RuntimeError("INTERNAL_SERVICE_SECRET is not configured")
    headers: dict[str, str] = {"X-Internal-Service": secret}
    if org_id:
        headers["X-Org-Id"] = org_id
    return headers