"""Downloads of a caller's attachments (SSRF protection)."""

import os
from typing import AsyncIterator
from urllib.parse import urlsplit

import httpx
from outbound_guard import BlockedTargetError, ResponseRefusedError, guarded_stream

MAX_ATTACHMENT_BYTES = 100 * 1024 * 1024
_DOWNLOAD_TIMEOUT_SECONDS = 300

_DEFAULT_HOSTS = frozenset(  # pragma: allowlist secret
    {"files.slack.com", "files-origin.slack.com"}
)  # pragma: allowlist secret


def allowed_download_hosts() -> frozenset[str]:
    """Slack's file hosts plus the operator's ``ALLOWED_DOWNLOAD_HOSTS``."""
    extra = os.getenv("ALLOWED_DOWNLOAD_HOSTS", "").split(",")
    return _DEFAULT_HOSTS | {  # pragma: allowlist secret
        h.strip().lower() for h in extra if h.strip()
    }  # pragma: allowlist secret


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


async def download_attachment(url: str, auth_header: str) -> AsyncIterator[bytes]:
    """The file's content. Raises when the host, its address, the status or the size is refused."""
    validate_download_url(url)
    async with guarded_stream(
        "GET",
        url,
        timeout=_DOWNLOAD_TIMEOUT_SECONDS,
        max_bytes=MAX_ATTACHMENT_BYTES,
        headers={"Authorization": auth_header},
    ) as (status, chunks):
        if status != 200:
            raise httpx.HTTPError(f"The file host answered HTTP {status}")
        async for chunk in chunks:
            yield chunk


async def start_download(url: str, auth_header: str) -> AsyncIterator[bytes]:
    """``download_attachment`` with the first chunk already read.

    A refusal is raised here, while the caller can still answer with an error status.
    """
    chunks = download_attachment(url, auth_header)
    first = await anext(chunks, b"")

    async def content() -> AsyncIterator[bytes]:
        yield first
        async for chunk in chunks:
            yield chunk

    return content()


def refusal_reason(error: Exception) -> str:
    """Why a download failed, without what the file host sent."""
    if isinstance(error, (BlockedTargetError, ResponseRefusedError)):
        return str(error)
    return "The file host did not return the file"
