from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
from typing import Any, Dict, Optional, Union

from fastapi import Depends, Header, HTTPException, Request

from src.core.metrics import ADMIN_ACTIONS_TOTAL, AUTH_FAILURES_TOTAL
from src.core.secret_policy import (
    describe_unusable_secret,
    is_placeholder_secret,
    usable_secret,
)


def _split_bearer(authorization: str) -> str:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Missing Bearer token")
    return authorization.split(" ", 1)[1].strip()


def _count_dots(token: str) -> int:
    return token.count(".")


@dataclass(frozen=True)
class OIDCPrincipal:
    subject: str
    email: Optional[str]
    org_id: Optional[str]
    team_node_id: Optional[str]
    claims: Dict[str, Any]


def authenticate_team_request(
    authorization: str = Header(default=""), *, session: Any = None
) -> tuple[str, Optional[OIDCPrincipal], str]:
    """Return (auth_kind, oidc_principal, raw_token_string).

    auth_kind: "team_token" | "oidc" | "impersonation"
    """
    mode = os.getenv("TEAM_AUTH_MODE", "token")  # token|oidc|both
    token = _split_bearer(authorization)

    dots = _count_dots(token)
    if dots == 1 and mode in ("token", "both"):
        return "team_token", None, token

    # 2 dots may be:
    # - OIDC JWT (RS256)
    # - OpenSRE-issued team impersonation JWT (HS256)
    if dots == 2:
        # Prefer impersonation if configured; it is explicitly issued by config_service.
        if usable_secret("IMPERSONATION_JWT_SECRET"):
            try:
                from src.core.impersonation import verify_team_impersonation_token

                claims = verify_team_impersonation_token(token)
                # Optional DB-backed allowlist: require that this token's `jti` was recorded at mint-time.
                if (
                    os.getenv("IMPERSONATION_JTI_DB_REQUIRE", "0") or "0"
                ).strip() == "1":
                    if session is None:
                        raise HTTPException(
                            status_code=503, detail="Database is not configured"
                        )
                    jti = str(claims.get("jti") or "").strip()
                    if not jti:
                        raise HTTPException(status_code=401, detail="Invalid token")
                    from src.db.repository import impersonation_jti_exists

                    if not impersonation_jti_exists(session, jti=jti):
                        raise HTTPException(status_code=401, detail="Invalid token")
                principal = OIDCPrincipal(
                    subject=str(claims.get("sub", "")),
                    email=claims.get("email"),
                    org_id=str(claims.get("org_id") or ""),
                    team_node_id=str(claims.get("team_node_id") or ""),
                    claims=claims,
                )
                return "impersonation", principal, token
            except HTTPException:
                raise
            except Exception:
                # fallthrough to OIDC if enabled
                pass

    if dots == 2 and mode in ("oidc", "both"):
        from src.core.oidc import load_oidc_config, verify_oidc_jwt

        cfg = load_oidc_config()
        if not cfg:
            AUTH_FAILURES_TOTAL.labels("oidc_disabled").inc()
            raise HTTPException(status_code=401, detail="OIDC is not configured")
        try:
            claims = verify_oidc_jwt(token, cfg=cfg)
        except Exception:
            AUTH_FAILURES_TOTAL.labels("oidc_invalid").inc()
            raise HTTPException(status_code=401, detail="Invalid token")

        sub = str(claims.get(cfg.subject_claim, ""))
        if not sub:
            AUTH_FAILURES_TOTAL.labels("oidc_missing_sub").inc()
            raise HTTPException(status_code=401, detail="Invalid token")

        org_id = claims.get(cfg.org_id_claim)
        team_node_id = claims.get(cfg.team_node_id_claim)
        principal = OIDCPrincipal(
            subject=sub,
            email=claims.get(cfg.email_claim),
            org_id=str(org_id) if org_id is not None else None,
            team_node_id=str(team_node_id) if team_node_id is not None else None,
            claims=claims,
        )
        return "oidc", principal, token

    AUTH_FAILURES_TOTAL.labels("unsupported_token").inc()
    raise HTTPException(status_code=401, detail="Invalid token")


@dataclass(frozen=True)
class AdminPrincipal:
    auth_kind: str  # "admin_token" | "org_admin_token" | "oidc"
    subject: str
    email: Optional[str]
    claims: Dict[str, Any]
    org_id: Optional[str] = None  # Set for org-scoped admins


def authenticate_admin_request(
    authorization: str = Header(default=""),
    x_admin_token: str = Header(default="", alias="X-Admin-Token"),
) -> AdminPrincipal:
    """Authenticate an admin request.

    Checks in order:
    1. Global super-admin token (ADMIN_TOKEN env var) - can access all orgs
    2. Org admin token (from RDS) - scoped to specific org
    3. OIDC JWT
    """
    mode = os.getenv("ADMIN_AUTH_MODE", "token")  # token|oidc|both

    # Gather candidate token string
    raw = ""
    if authorization and authorization.lower().startswith("bearer "):
        raw = authorization.split(" ", 1)[1].strip()
    elif x_admin_token:
        raw = x_admin_token.strip()

    if not raw:
        ADMIN_ACTIONS_TOTAL.labels("auth", "denied").inc()
        raise HTTPException(status_code=401, detail="Missing admin token")

    # 1) Global super-admin token (break-glass / internal ops)
    configured = os.getenv("ADMIN_TOKEN")
    if (
        configured
        and mode in ("token", "both")
        and secrets.compare_digest(raw.encode(), configured.encode())
    ):
        if is_placeholder_secret(configured):
            ADMIN_ACTIONS_TOTAL.labels("auth", "denied").inc()  # pragma: allowlist secret
            raise HTTPException(
                status_code=503, detail=describe_unusable_secret("ADMIN_TOKEN")  # pragma: allowlist secret
            )
        return AdminPrincipal(
            auth_kind="admin_token",
            subject="super_admin",
            email=None,
            claims={},
            org_id=None,
        )

    # 2) Org admin token from RDS (per-org admins)
    if mode in ("token", "both") and _count_dots(raw) == 1:
        pepper = usable_secret("TOKEN_PEPPER")
        if pepper:
            from src.db.repository import authenticate_org_admin_token
            from src.db.session import get_db

            db = next(get_db())
            try:
                principal = authenticate_org_admin_token(
                    db,
                    bearer=raw,
                    pepper=pepper,
                    update_last_used=True,
                )
                return AdminPrincipal(
                    auth_kind="org_admin_token",
                    subject=f"org_admin:{principal.org_id}",
                    email=None,
                    claims={},
                    org_id=principal.org_id,
                )
            except ValueError:
                # Not a valid org admin token, continue to other methods
                pass
            finally:
                db.close()

    # 3) OIDC JWT
    if mode in ("oidc", "both") and _count_dots(raw) == 2:
        from src.core.oidc import load_oidc_config, verify_oidc_jwt

        cfg = load_oidc_config()
        if not cfg:
            ADMIN_ACTIONS_TOTAL.labels("auth", "denied").inc()
            raise HTTPException(status_code=503, detail="OIDC is not configured")
        try:
            claims = verify_oidc_jwt(raw, cfg=cfg)
        except Exception:
            ADMIN_ACTIONS_TOTAL.labels("auth", "denied").inc()
            raise HTTPException(status_code=401, detail="Invalid admin token")

        groups = claims.get(cfg.groups_claim, [])
        if isinstance(groups, str):
            groups = [groups]
        if cfg.admin_group and cfg.admin_group not in set(groups or []):
            ADMIN_ACTIONS_TOTAL.labels("auth", "denied").inc()
            raise HTTPException(status_code=403, detail="Not an admin")

        sub = str(claims.get(cfg.subject_claim, ""))
        if not sub:
            ADMIN_ACTIONS_TOTAL.labels("auth", "denied").inc()
            raise HTTPException(status_code=401, detail="Invalid admin token")

        # OIDC admins may have org_id in claims
        org_id = claims.get("org_id")
        return AdminPrincipal(
            auth_kind="oidc",
            subject=sub,
            email=claims.get(cfg.email_claim),
            claims=claims,
            org_id=str(org_id) if org_id else None,
        )

    ADMIN_ACTIONS_TOTAL.labels("auth", "denied").inc()
    raise HTTPException(status_code=401, detail="Invalid admin token")


def require_admin(
    principal: AdminPrincipal = Depends(authenticate_admin_request),
) -> AdminPrincipal:
    """FastAPI dependency for requiring admin authentication."""
    return principal


@dataclass(frozen=True)
class TeamPrincipal:
    """Principal for team-level authentication."""

    auth_kind: str  # "team_token" | "oidc" | "impersonation"
    org_id: str
    team_node_id: str
    subject: Optional[str] = None
    email: Optional[str] = None
    token: Optional[str] = None


_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def require_team_auth(
    request: Request,
    authorization: str = Header(default=""),
) -> TeamPrincipal:
    """
    Authenticate a team request and return a TeamPrincipal.

    This is a FastAPI dependency that validates team tokens and extracts
    org_id and team_node_id for use in team-level API routes.
    """
    from src.db.repository import Principal, authenticate_bearer_token
    from src.db.session import get_db

    mode = os.getenv("TEAM_AUTH_MODE", "token")
    token = _split_bearer(authorization)

    dots = _count_dots(token)

    # Team token format: token_id.secret
    if dots == 1 and mode in ("token", "both"):
        pepper = usable_secret("TOKEN_PEPPER")
        if not pepper:
            AUTH_FAILURES_TOTAL.labels("token_pepper_missing").inc()
            raise HTTPException(
                status_code=503, detail=describe_unusable_secret("TOKEN_PEPPER")
            )

        db = next(get_db())
        try:
            principal: Principal = authenticate_bearer_token(
                db,
                bearer=token,
                pepper=pepper,
                update_last_used=True,
            )

            return TeamPrincipal(
                auth_kind="team_token",
                org_id=principal.org_id,
                team_node_id=principal.team_node_id,
                token=token,
            )
        except ValueError as e:
            AUTH_FAILURES_TOTAL.labels("team_token_invalid").inc()
            raise HTTPException(status_code=401, detail=str(e))
        finally:
            db.close()

    # OIDC or impersonation JWT
    if dots == 2:
        auth_kind, principal, _ = authenticate_team_request(authorization)
        if principal:
            # The agent's session token. Its shell can read it, so it must not write.
            if auth_kind == "impersonation" and request.method not in _READ_METHODS:
                raise HTTPException(
                    status_code=403, detail="Token is read-only (team:read)"
                )
            return TeamPrincipal(
                auth_kind=auth_kind,
                org_id=principal.org_id or "",
                team_node_id=principal.team_node_id or "",
                subject=principal.subject,
                email=principal.email,
                token=token,
            )

    AUTH_FAILURES_TOTAL.labels("team_auth_failed").inc()
    raise HTTPException(status_code=401, detail="Invalid token")


def require_team_or_admin(  # pragma: allowlist secret
    request: Request,
    authorization: str = Header(default=""),  # pragma: allowlist secret
) -> Union[TeamPrincipal, AdminPrincipal]:  # pragma: allowlist secret
    try:
        team = require_team_auth(request, authorization)
    except HTTPException as exc:
        if exc.status_code != 401:
            raise
        return authenticate_admin_request(authorization, "")  # pragma: allowlist secret
    if not team.org_id or not team.team_node_id:
        raise HTTPException(status_code=403, detail="Team scope required")
    return team


def require_admin_on_team_route(  # pragma: allowlist secret
    request: Request,
    authorization: str = Header(default=""),  # pragma: allowlist secret
    x_admin_token: str = Header(default="", alias="X-Admin-Token"),  # pragma: allowlist secret
) -> AdminPrincipal:  # pragma: allowlist secret
    """Admin login on a route that team users can find: a valid team login gets 403."""  # pragma: allowlist secret
    try:
        return authenticate_admin_request(authorization, x_admin_token)  # pragma: allowlist secret
    except HTTPException as exc:
        if exc.status_code != 401 or not authorization:
            raise
    require_team_auth(request, authorization)
    raise HTTPException(status_code=403, detail="Only admins can do this.")  # pragma: allowlist secret


@dataclass(frozen=True)  # pragma: allowlist secret
class WriteScope:
    """Organization a proposal is written to, taken from verified credentials."""

    org_id: str
    team_node_id: Optional[str]
    subject: str


def require_proposal_scope(
    request: Request,
    authorization: str = Header(default=""),  # pragma: allowlist secret
    x_internal_service: str = Header(  # pragma: allowlist secret
        default="", alias="X-Internal-Service"  # pragma: allowlist secret
    ),
    x_org_id: str = Header(default="", alias="X-Org-Id"),  # pragma: allowlist secret
    x_team_node_id: str = Header(default="", alias="X-Team-Node-Id"),  # pragma: allowlist secret
) -> WriteScope:
    """Scope for agent-proposed records: a team, operator, or service caller.

    ``X-Org-Id`` only selects the org for callers that are not bound to one
    (internal services and the shared operator token).
    """
    from src.api.internal_auth import require_internal_service

    if x_internal_service:
        service = require_internal_service(request, x_internal_service)
        if not x_org_id:
            raise HTTPException(status_code=400, detail="X-Org-Id header is required")
        return WriteScope(x_org_id, x_team_node_id or None, service)

    principal = require_team_or_admin(request, authorization)  # pragma: allowlist secret
    if isinstance(principal, TeamPrincipal):
        return WriteScope(
            principal.org_id,
            principal.team_node_id,
            principal.subject or f"team:{principal.team_node_id}",
        )

    org_id = principal.org_id or x_org_id
    if not org_id:
        raise HTTPException(status_code=400, detail="X-Org-Id header is required")
    if x_org_id and x_org_id != org_id:
        raise HTTPException(status_code=403, detail="Organization scope mismatch")
    return WriteScope(org_id, x_team_node_id or None, principal.subject)
