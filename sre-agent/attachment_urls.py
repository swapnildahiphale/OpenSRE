"""Where the server may download a caller's attachment from (SSRF protection)."""

import os
from urllib.parse import urlsplit

_DEFAULT_HOSTS = frozenset({"files.slack.com", "files-origin.slack.com"})  # pragma: allowlist secret


def allowed_download_hosts() -> frozenset[str]:
    """Slack's file hosts plus the operator's ``ALLOWED_DOWNLOAD_HOSTS``."""
    extra = os.getenv("ALLOWED_DOWNLOAD_HOSTS", "").split(",")
    return _DEFAULT_HOSTS | {h.strip().lower() for h in extra if h.strip()}  # pragma: allowlist secret


def validate_download_url(url: str) -> None:
    """Raise ValueError unless ``url`` points at an allowed host."""
    parsed = urlsplit(url)
    if parsed.scheme not in ("https", "http"):
        raise ValueError(f"Invalid URL scheme: {parsed.scheme}")
    host = (parsed.hostname or "").lower()
    if not host:
        raise ValueError("Missing hostname in download URL")
    allowed = allowed_download_hosts()
    if host not in allowed:
        raise ValueError(
            f"Download host '{host}' is not allowed. "
            f"Allowed: {', '.join(sorted(allowed))}. "
            "Add hosts with ALLOWED_DOWNLOAD_HOSTS"
        )
