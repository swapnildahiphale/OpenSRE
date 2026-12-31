"""Shared internal service-to-service authentication (fail-closed).

``X-Internal-Service`` carries one of:

* the shared ``INTERNAL_SERVICE_SECRET``, which has no organization scope; or
* a service token: a JWT signed with that secret, valid for at most five
  minutes, naming the calling service (``iss``) and one organization (``org_id``).
"""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
from typing import Optional

import structlog
from fastapi import Header, HTTPException, Request

from src.core.secret_policy import describe_unusable_secret, usable_secret

logger = structlog.get_logger(__name__)

SERVICE_TOKEN_AUDIENCE = "opensre-config-service-internal"
MAX_SERVICE_TOKEN_TTL_SECONDS = 300


@dataclass(frozen=True)  # pragma: allowlist secret
class InternalCaller:
    service: str
    # Set only for signed service tokens; the shared secret is not org-bound.
    org_id: Optional[str] = None


def configured_internal_service_secret() -> str:
    return usable_secret("INTERNAL_SERVICE_SECRET")


def _decode_service_token(token: str, secret: str) -> Optional[InternalCaller]:
    import jwt

    try:
        claims = jwt.decode(
            token,
            key=secret,
            algorithms=["HS256"],
            audience=SERVICE_TOKEN_AUDIENCE,
            options={"require": ["exp", "iat", "iss", "org_id"]},
        )
        lifetime = int(claims["exp"]) - int(claims["iat"])
    except (jwt.PyJWTError, TypeError, ValueError):
        return None
    service, org_id = claims["iss"], claims["org_id"]
    if not (isinstance(service, str) and service):
        return None
    if not (isinstance(org_id, str) and org_id):
        return None
    if lifetime > MAX_SERVICE_TOKEN_TTL_SECONDS:
        return None
    return InternalCaller(service=service, org_id=org_id)


def verify_internal_service_header(header_value: str) -> InternalCaller:
    configured = configured_internal_service_secret()
    if not configured:
        raise HTTPException(
            status_code=503,
            detail=(
                "Internal service authentication is not configured: "
                + describe_unusable_secret("INTERNAL_SERVICE_SECRET")
            ),
        )
    if not header_value:
        raise HTTPException(status_code=401, detail="Missing internal service header")
    # compare_digest rejects non-ASCII str, so compare bytes.
    if secrets.compare_digest(header_value.encode(), configured.encode()):
        return InternalCaller(service="shared-secret")
    caller = None
    if header_value.isascii() and header_value.count(".") == 2:
        caller = _decode_service_token(header_value, configured)
    if caller is None:
        raise HTTPException(status_code=403, detail="Invalid internal service token")
    return caller


def _authenticate(request: Request, header_value: str) -> InternalCaller:
    try:
        return verify_internal_service_header(header_value)
    except HTTPException as exc:
        _log_denied(request, exc)
        raise


def _log_denied(
    request: Request, exc: HTTPException, caller: Optional[InternalCaller] = None
) -> None:
    logger.warning(
        "internal_auth_denied",
        method=request.method,
        path=request.url.path,
        status=exc.status_code,
        reason=exc.detail,
        caller=caller.service if caller else None,
        caller_org=caller.org_id if caller else None,
        client=request.client.host if request.client else None,
    )


def _deny(
    request: Request, caller: InternalCaller, status_code: int, detail: str
) -> HTTPException:
    exc = HTTPException(status_code=status_code, detail=detail)
    _log_denied(request, exc, caller)
    return exc


def require_internal_service(
    request: Request,
    x_internal_service: str = Header(  # pragma: allowlist secret
        default="", alias="X-Internal-Service"
    ),
) -> str:
    caller = _authenticate(request, x_internal_service)
    if caller.org_id is not None:
        # These routes do not filter on the caller's org, so accepting an
        # org-bound token here would silently widen it.
        raise _deny(
            request, caller, 403, "Org-bound service token is not valid for this route"
        )
    return caller.service


def require_internal_org_scope(
    org_id: str,
    request: Request,
    x_org_id: str = Header(default="", alias="X-Org-Id"),
    x_internal_service: str = Header(  # pragma: allowlist secret
        default="", alias="X-Internal-Service"  # pragma: allowlist secret
    ),
) -> InternalCaller:
    """Ensure the caller may act on the path org (credential reads)."""
    caller = _authenticate(request, x_internal_service)
    if caller.org_id is not None:
        if caller.org_id != org_id:
            raise _deny(request, caller, 403, "Organization scope mismatch")
        return caller
    if os.getenv("INTERNAL_CREDENTIALS_REQUIRE_SIGNED_TOKEN", "0").strip() == "1":
        raise _deny(
            request,
            caller,
            403,
            "Credential reads require an org-bound service token",
        )
    if not x_org_id:
        raise _deny(request, caller, 401, "Missing X-Org-Id header")
    if x_org_id != org_id:
        raise _deny(request, caller, 403, "Organization scope mismatch")
    return caller


def require_org_bound_service(
    request: Request,
    x_internal_service: str = Header(  # pragma: allowlist secret
        default="", alias="X-Internal-Service"  # pragma: allowlist secret
    ),
) -> InternalCaller:
    """Accept only a signed service token; the shared secret is refused."""
    caller = _authenticate(request, x_internal_service)
    if caller.org_id is None:
        raise _deny(
            request, caller, 403, "This route requires an org-bound service token"
        )
    return caller
