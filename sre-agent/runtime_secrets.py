"""Platform secrets: held in server memory, never in the environment of the agent's shell.

The Claude CLI and every Bash command it runs inherit ``os.environ``, so a secret
that stays there is readable by the LLM. ``seal_platform_secrets`` moves the server's
own credentials into this module and stops same-user processes from reading
``/proc/<server pid>/environ``.
"""

from __future__ import annotations

import ctypes
import logging
import math
import os
import re
import sys
from typing import Any
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

# Nothing the LLM's shell runs needs these, so an operator cannot expose them. Some
# belong to other services: ``env_file: .env`` hands them to every container.
PLATFORM_SECRETS = frozenset(
    {
        "ADMIN_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN",  # pragma: allowlist secret
        "CLAUDE_CODE_OAUTH_TOKEN", "DATABASE_URL", "ENCRYPTION_KEY",
        "IMPERSONATION_JWT_SECRET", "INTERNAL_SERVICE_SECRET",
        "INVESTIGATE_AUTH_TOKEN", "JWT_SECRET", "LANGFUSE_SECRET_KEY",
        "LITELLM_MASTER_KEY", "LMNR_PROJECT_API_KEY", "NEO4J_PASSWORD",  # pragma: allowlist secret
        "NVIDIA_API_KEY", "OPENAI_API_KEY", "OPENROUTER_API_KEY",
        "OPENSRE_TEAM_TOKEN", "POSTGRES_PASSWORD", "SANDBOX_TOKEN_SECRET",
        "TEAM_TOKEN", "TOKEN_PEPPER",
    }
)

# Values published in this repository, so anyone can present them.
_PUBLISHED = frozenset(
    {
        "opensre-local-internal-auth-dev-token",  # pragma: allowlist secret
        "opensre-local-investigate-dev-token",  # pragma: allowlist secret
        "local-dev-jwt-secret-change-in-prod",  # pragma: allowlist secret
    }
)
_PLACEHOLDER_PREFIXES = ("change-me", "changeme", "generate-with", "your-", "replace-")

_SECRET_NAME = re.compile(
    r"SECRET|TOKEN|PASSW|PEPPER|CREDENTIAL|API_?KEY|ACCESS_KEY|PRIVATE_KEY"
    r"|ENCRYPTION_KEY|PWD$|PASS$|CONNECTION_STRING",
    re.IGNORECASE,
)
_MIN_REDACT_LENGTH = 8
_REDACTED = "<redacted>"
_PR_SET_DUMPABLE = 4

_sealed: dict[str, str] = {}
_session_secrets: set[str] = set()


def is_placeholder_secret(value: str) -> bool:
    value = value.strip().lower()
    return value in _PUBLISHED or value.startswith(_PLACEHOLDER_PREFIXES)


def get_secret(name: str) -> str:
    """The secret, or "" when it is unset or a published placeholder."""
    value = (os.getenv(name) or _sealed.get(name) or "").strip()
    return "" if is_placeholder_secret(value) else value


def describe_unusable_secret(name: str) -> str:
    raw = (os.getenv(name) or _sealed.get(name) or "").strip()
    reason = "is set to a published placeholder" if raw else "is not set"
    return f"{name} {reason}; generate one with: openssl rand -hex 32"


def positive_number(name: str, default: float, *, zero_ok: bool = False) -> float:  # pragma: allowlist secret
    """A positive number from the environment; the default when blank or invalid."""  # pragma: allowlist secret
    raw = os.getenv(name, "").strip()
    if not raw:
        return default  # pragma: allowlist secret
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if math.isfinite(value) and (value > 0 or (zero_ok and value == 0)):
        return value
    logger.error("%s=%r is not a positive number; using %g", name, raw, default)  # pragma: allowlist secret
    return default  # pragma: allowlist secret


def seal_platform_secrets() -> None:
    """Take platform secrets out of ``os.environ``. Call once, at server startup."""
    for name in PLATFORM_SECRETS:
        value = os.environ.pop(name, None)
        if value:
            _sealed[name] = value
    if sys.platform != "linux":
        logger.warning("Cannot hide the server's initial environment on this platform")
        return
    # os.environ.pop does not clear /proc/self/environ; a non-dumpable process's
    # /proc files belong to root, so a shell with the same uid cannot open them.
    libc = ctypes.CDLL(None, use_errno=True)  # pragma: allowlist secret
    if libc.prctl(_PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "prctl(PR_SET_DUMPABLE) failed")


def register_session_secret(value: str) -> None:
    """Redact a runtime credential (for example a minted team token) from output."""
    if len(value) >= _MIN_REDACT_LENGTH:
        _session_secrets.add(value)


def forget_session_secret(value: str) -> None:
    _session_secrets.discard(value)


def _secret_values() -> list[str]:
    values = set(_session_secrets) | set(_sealed.values())
    for name, value in os.environ.items():
        if _SECRET_NAME.search(name):
            values.add(value.strip())
        elif "://" in value and "@" in value:
            try:
                url = urlsplit(value)
                values.add(url.password or url.username or "")
            except ValueError:
                continue
    usable = (
        v
        for v in values
        # Paths (…_TOKEN_FILE) are not secrets.
        if len(v) >= _MIN_REDACT_LENGTH and not v.startswith("/")
    )
    # Longest first, so a secret containing another is replaced whole.
    return sorted(usable, key=len, reverse=True)  # pragma: allowlist secret


def redact_text(text: str) -> str:
    for value in _secret_values():
        text = text.replace(value, _REDACTED)
    return text


def redact(data: Any) -> Any:
    """Copy of ``data`` with secret values removed from every string."""
    if isinstance(data, str):
        return redact_text(data)
    if isinstance(data, dict):
        return {key: redact(value) for key, value in data.items()}
    if isinstance(data, (list, tuple)):
        return [redact(value) for value in data]
    return data
