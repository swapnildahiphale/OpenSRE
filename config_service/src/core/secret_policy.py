"""Reject secrets whose values are published in this repository."""

from __future__ import annotations

import os

_PUBLISHED_VALUES = frozenset(
    {
        "local-admin-token",  # pragma: allowlist secret
        "localdev-pepper-must-be-32-chars-minimum!!",  # pragma: allowlist secret
        "local-dev-impersonation-secret-32chars!!",  # pragma: allowlist secret
        "local-dev-jwt-secret-change-in-prod",  # pragma: allowlist secret
        "opensre-local-internal-auth-dev-token",  # pragma: allowlist secret
        "opensre-local-investigate-dev-token",  # pragma: allowlist secret
    }
)
_PLACEHOLDER_PREFIXES = ("change-me", "changeme", "generate-with", "your-", "replace-")


def is_placeholder_secret(value: str) -> bool:
    normalized = value.strip().lower()
    return normalized in _PUBLISHED_VALUES or normalized.startswith(
        _PLACEHOLDER_PREFIXES
    )


def usable_secret(name: str) -> str:
    """Return the configured secret, or "" when it is unset or publicly known."""
    value = (os.getenv(name) or "").strip()
    return "" if is_placeholder_secret(value) else value


def describe_unusable_secret(name: str) -> str:
    if (os.getenv(name) or "").strip():
        return f"{name} is set to a publicly known placeholder; generate a new value"
    return f"{name} is not set"
