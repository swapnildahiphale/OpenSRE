"""SSO Authentication endpoints for OAuth/OIDC login."""

import base64
import json
import logging
import os
import re
import secrets
from datetime import datetime, timedelta
from typing import Any, Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ...core.outbound_guard import BlockedTargetError, ResponseRefusedError, guarded_fetch
from ...core.security import get_token_pepper, hash_token
from ...db.models import SSOConfig, TeamToken
from ...db.session import get_db

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/auth/sso", tags=["sso"])


class TokenExchangeRequest(BaseModel):
    org_id: str
    code: str
    redirect_uri: str


class TokenExchangeResponse(BaseModel):
    session_token: str
    email: str
    name: Optional[str] = None
    role: str  # admin or team
    org_id: str


async def _idp_request(provider_type: str, method: str, url: str, **kwargs) -> httpx.Response:
    if provider_type in ("google", "azure"):  # fixed hosts, which may need an egress proxy
        async with httpx.AsyncClient(timeout=30) as client:
            return await client.request(method, url, **kwargs)
    return await guarded_fetch(method, url, timeout=30, **kwargs)


def _idp_error(response: httpx.Response) -> str:
    """The status and OAuth error code. The rest of the answer only goes to the log."""
    logger.warning("Identity provider: HTTP %s %.500r", response.status_code, response.text)
    try:
        code = response.json().get("error")
    except (ValueError, AttributeError):
        code = None
    if isinstance(code, str) and re.fullmatch(r"[a-z_]{1,64}", code):
        return f"HTTP {response.status_code} ({code})"
    return f"HTTP {response.status_code}"


def _sso_client_secret() -> str:
    """Entra/OIDC client secret from config-service env (not stored in DB)."""
    return os.getenv("SSO_CLIENT_SECRET", "").strip()


def _generate_token_id() -> str:
    """Generate a unique token ID."""
    return f"sso_{secrets.token_urlsafe(8)}"


def _generate_token_secret() -> str:
    """Generate a secure token secret."""
    return secrets.token_urlsafe(32)


def _sso_token_hash(secret: str) -> str:
    """Hash like mint_team_token so /api/v1/auth/me accepts the cookie."""
    return hash_token(secret, pepper=get_token_pepper())


def _sso_team_node_id() -> str:
    """Team node SSO sessions attach to. Default matches self-hosted `default`."""
    return os.getenv("SSO_DEFAULT_TEAM_NODE_ID", "default")


def _id_token_claims(id_token: Optional[str]) -> dict[str, Any]:
    """Decode ID-token payload without verifying the signature.

    The token just arrived from the provider token endpoint. We only
    read claims as a fallback when Graph userinfo omits email.
    """
    if not id_token or id_token.count(".") < 2:
        return {}
    payload = id_token.split(".")[1]
    padding = "=" * (-len(payload) % 4)
    try:
        decoded = base64.urlsafe_b64decode(payload + padding)
        claims = json.loads(decoded)
        return claims if isinstance(claims, dict) else {}
    except (ValueError, json.JSONDecodeError):
        return {}


def _resolve_sso_email(
    userinfo: dict[str, Any],
    id_token_claims: Optional[dict[str, Any]],
    email_claim: str,
) -> Optional[str]:
    """First identifier that looks like an email.

    Graph userinfo often omits `email` unless the optional claim is set.
    Entra still returns `preferred_username` or `upn` for work accounts.
    """
    sources = [userinfo]
    if id_token_claims:
        sources.append(id_token_claims)
    keys = (email_claim, "email", "preferred_username", "upn")
    for source in sources:
        for key in keys:
            value = source.get(key)
            if isinstance(value, str) and "@" in value:
                return value
    return None


def _resolve_sso_name(
    userinfo: dict[str, Any],
    id_token_claims: Optional[dict[str, Any]],
    name_claim: str,
) -> Optional[str]:
    """First non-empty display name from OIDC claims.

    Graph userinfo may omit `name`; Entra often returns `displayName` on the
    ID token or `given_name` + `family_name` instead.
    """
    sources = [userinfo]
    if id_token_claims:
        sources.append(id_token_claims)
    keys = (name_claim, "name", "displayName")
    for source in sources:
        for key in keys:
            value = source.get(key)
            if isinstance(value, str):
                stripped = value.strip()
                if stripped:
                    return stripped

    for source in sources:
        given: Optional[str] = None
        family: Optional[str] = None
        for key in ("given_name", "givenName"):
            value = source.get(key)
            if isinstance(value, str) and value.strip():
                given = value.strip()
                break
        for key in ("family_name", "surname", "familyName"):
            value = source.get(key)
            if isinstance(value, str) and value.strip():
                family = value.strip()
                break
        if given and family:
            return f"{given} {family}"
        if given:
            return given
        if family:
            return family

    return None


def _apply_sso_display_name(token: TeamToken, name: object) -> None:
    """Persist Entra display name when present. Never clear a stored name."""
    if not isinstance(name, str):
        return
    stripped = name.strip()
    if not stripped:
        return
    token.display_name = stripped[:256]


@router.post("/exchange", response_model=TokenExchangeResponse)
async def exchange_auth_code(
    body: TokenExchangeRequest,
    db: Session = Depends(get_db),
):
    """
    Exchange an OAuth authorization code for a session token.

    This endpoint:
    1. Gets the org's SSO config
    2. Exchanges the code for OAuth tokens
    3. Validates the ID token / fetches user info
    4. Creates or updates a token for the user
    5. Returns a session token
    """
    # Get SSO config
    config = (
        db.query(SSOConfig)
        .filter(SSOConfig.org_id == body.org_id, SSOConfig.enabled == True)
        .first()
    )

    if not config:
        raise HTTPException(
            status_code=400, detail="SSO not configured for this organization"
        )

    if not config.client_id:
        raise HTTPException(status_code=400, detail="SSO configuration incomplete")

    client_secret = _sso_client_secret()
    if not client_secret:
        raise HTTPException(
            status_code=500,
            detail="SSO client secret not configured (set SSO_CLIENT_SECRET on config-service)",
        )

    # Build token endpoint URL
    if config.provider_type == "google":
        token_url = "https://oauth2.googleapis.com/token"
        userinfo_url = "https://openidconnect.googleapis.com/v1/userinfo"
    elif config.provider_type == "azure":
        tenant = config.tenant_id or "common"
        token_url = f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
        userinfo_url = "https://graph.microsoft.com/oidc/userinfo"
    else:
        issuer = config.issuer.rstrip("/") if config.issuer else ""
        token_url = f"{issuer}/token"
        userinfo_url = f"{issuer}/userinfo"

    try:
        # Exchange code for tokens
        token_resp = await _idp_request(
            config.provider_type,
            "POST",
            token_url,
            data={
                "grant_type": "authorization_code",
                "code": body.code,
                "redirect_uri": body.redirect_uri,
                "client_id": config.client_id,
                "client_secret": client_secret,
            },
        )

        if token_resp.status_code != 200:
            raise HTTPException(
                status_code=400,
                detail=f"Token exchange failed: {_idp_error(token_resp)}",
            )

        tokens = token_resp.json()
        access_token = tokens.get("access_token")
        id_token = tokens.get("id_token")

        if not access_token:
            raise HTTPException(status_code=400, detail="No access token received")

        # Fetch the user profile
        userinfo_resp = await _idp_request(  # pragma: allowlist secret
            config.provider_type,
            "GET",
            userinfo_url,  # pragma: allowlist secret
            headers={"Authorization": f"Bearer {access_token}"},
        )

        if userinfo_resp.status_code != 200:  # pragma: allowlist secret
            raise HTTPException(
                status_code=400,
                detail=f"Failed to get user info: {_idp_error(userinfo_resp)}",  # pragma: allowlist secret
            )

        userinfo = userinfo_resp.json()  # pragma: allowlist secret

    except (BlockedTargetError, ResponseRefusedError) as e:
        raise HTTPException(status_code=400, detail=f"Identity provider: {e}")
    except httpx.RequestError as e:
        logger.warning("SSO request to the identity provider failed: %r", e)
        raise HTTPException(status_code=500, detail="Could not reach the identity provider")
    except ValueError:
        raise HTTPException(
            status_code=400, detail="The identity provider's response is not valid"
        )

    # Extract user details. Prefer Graph userinfo, then ID-token claims.
    email_claim = config.email_claim or "email"
    name_claim = config.name_claim or "name"
    groups_claim = config.groups_claim or "groups"
    token_claims = _id_token_claims(id_token)

    email = _resolve_sso_email(userinfo, token_claims, email_claim)
    name = _resolve_sso_name(userinfo, token_claims, name_claim)
    groups = userinfo.get(groups_claim, [])

    if not email:
        raise HTTPException(status_code=400, detail="No email in user info")

    # Check allowed domains
    if config.allowed_domains:
        allowed = [d.strip().lower() for d in config.allowed_domains.split(",")]
        email_domain = email.split("@")[-1].lower()
        if email_domain not in allowed:
            raise HTTPException(
                status_code=403, detail=f"Email domain '{email_domain}' not allowed"
            )

    # Determine role
    role = "team"  # default
    if config.admin_group:
        if isinstance(groups, list) and config.admin_group in groups:
            role = "admin"

    # Create or find session token for this user
    # Look for existing SSO token for this email
    existing_token = (
        db.query(TeamToken)
        .filter(
            TeamToken.org_id == body.org_id,
            TeamToken.label == f"sso:{email}",
            TeamToken.revoked_at.is_(None),
        )
        .first()
    )

    token_secret = _generate_token_secret()

    # Attach SSO users to the org's working team, not a fake node.
    sso_team_node = _sso_team_node_id()

    if existing_token:
        # Update existing token
        existing_token.token_hash = _sso_token_hash(token_secret)
        existing_token.last_used_at = datetime.utcnow()
        existing_token.expires_at = datetime.utcnow() + timedelta(days=7)
        _apply_sso_display_name(existing_token, name)
        token_id = existing_token.token_id
    else:
        # Create new token
        token_id = _generate_token_id()
        new_token = TeamToken(
            org_id=body.org_id,
            team_node_id=sso_team_node,
            token_id=token_id,
            token_hash=_sso_token_hash(token_secret),
            label=f"sso:{email}",
            permissions=(
                ["config:read", "config:write", "agent:invoke"]
                if role == "team"
                else [
                    "config:read",
                    "config:write",
                    "tokens:issue",
                    "tokens:revoke",
                    "agent:invoke",
                    "audit:read",
                    "audit:export",
                ]
            ),
            expires_at=datetime.utcnow() + timedelta(days=7),
            issued_by=f"sso:{email}",
        )
        _apply_sso_display_name(new_token, name)
        db.add(new_token)

    db.commit()

    # Return session token (token_id.secret format)
    session_token = f"{token_id}.{token_secret}"

    return TokenExchangeResponse(
        session_token=session_token,
        email=email,
        name=name,
        role=role,
        org_id=body.org_id,
    )
