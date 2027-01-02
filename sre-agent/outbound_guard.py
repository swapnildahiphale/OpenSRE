"""Requests to URLs that users can set (SSRF protection).

config_service/src/core/outbound_guard.py is a copy of this file: keep them identical.
web_ui/src/lib/outboundGuard.ts uses the same rules, and
test-infra/outbound_guard_cases.json tests all three.
"""

import asyncio
import ipaddress
import logging
import os
import re
import socket
from contextlib import asynccontextmanager
from typing import AsyncIterator

import httpx

logger = logging.getLogger(__name__)

_NON_PUBLIC = [
    ipaddress.ip_network(n)
    for n in (
        "0.0.0.0/8",
        "10.0.0.0/8",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.0.0.0/24",
        "192.0.2.0/24",
        "192.88.99.0/24",
        "192.168.0.0/16",
        "198.18.0.0/15",
        "198.51.100.0/24",
        "203.0.113.0/24",
        "224.0.0.0/4",
        "240.0.0.0/4",
        "168.63.129.16/32",
        "2001::/23",
        "2001:db8::/32",
        "2002::/16",
        "3fff::/20",
    )
]
_PUBLIC_IPV6 = ipaddress.ip_network("2000::/3")
_NAT64 = ipaddress.ip_network("64:ff9b::/96")

# These give out cloud credentials, so only an entry for the address itself permits them.
_METADATA = [
    ipaddress.ip_network(n)
    for n in (
        "169.254.0.0/16",
        "100.100.100.200/32",
        "168.63.129.16/32",
        "fe80::/10",
        "fd00:ec2::254/128",
        "fd20:ce::254/128",
    )
]
_METADATA_HOSTS = {
    "metadata",
    "metadata.google.internal",
    "metadata.goog",
    "instance-data",
    "instance-data.ec2.internal",
}


class BlockedTargetError(ValueError):
    """The target is not allowed. The message is safe to show to the caller."""


class ResponseRefusedError(Exception):
    """The response is too large or uses an encoding that was not asked for."""


def _normalize_host(host: str) -> str:
    return host.strip().lower().strip("[]").removesuffix(".")


def _is_address(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True  # pragma: allowlist secret


def _allowlist() -> tuple[set[str], list]:
    """Hosts and networks from the operator's ``OUTBOUND_PRIVATE_ALLOWLIST``."""
    hosts, networks = set(), []
    for raw in os.getenv("OUTBOUND_PRIVATE_ALLOWLIST", "").split(","):
        entry = _normalize_host(raw)
        if not entry:
            continue
        if _is_address(entry) or re.fullmatch(r"[0-9a-f.:]+/\d+", entry):
            try:
                networks.append(ipaddress.ip_network(entry, strict=False))
                continue
            except ValueError:
                pass
        elif re.fullmatch(r"[a-z0-9_.-]+", entry):
            hosts.add(entry)
            continue
        logger.error("OUTBOUND_PRIVATE_ALLOWLIST: ignoring invalid entry %r", entry)
    return hosts, networks


def address_allowed(address: str, host: str = "") -> bool:
    try:
        ip = ipaddress.ip_address(address.split("%")[0])
    except ValueError:
        return False
    if ip.version == 6:
        # An IPv4-mapped or NAT64 address connects to the IPv4 address inside it.
        if ip in _NAT64:
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        else:
            ip = ip.ipv4_mapped or ip

    hosts, networks = _allowlist()
    metadata = [n for n in _METADATA if ip in n]
    if any(ip in n and all(n.prefixlen >= m.prefixlen for m in metadata) for n in networks):
        return True  # pragma: allowlist secret
    if metadata:
        return False
    if _normalize_host(host) in hosts:
        return True  # pragma: allowlist secret
    if ip.version == 6 and ip not in _PUBLIC_IPV6:
        return False
    return not any(ip in n for n in _NON_PUBLIC)


async def resolve_target(url: str | httpx.URL) -> list[str]:
    """The addresses ``url`` may connect to. Raises BlockedTargetError if any is not allowed."""
    try:
        parsed = httpx.URL(url)
        host = _normalize_host(parsed.raw_host.decode("ascii"))
    except (httpx.InvalidURL, UnicodeError) as e:
        raise BlockedTargetError("The URL is not valid") from e
    if parsed.scheme not in ("http", "https"):
        raise BlockedTargetError("Only http and https URLs are allowed")
    if not host:
        raise BlockedTargetError("The URL is not valid")
    if parsed.userinfo:  # pragma: allowlist secret
        raise BlockedTargetError("The URL must not contain a username or password")
    if host in _METADATA_HOSTS and host not in _allowlist()[0]:
        raise BlockedTargetError("The URL points to a cloud metadata service")

    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        found = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)  # pragma: allowlist secret
    except (OSError, UnicodeError) as e:
        raise httpx.ConnectError("Could not resolve the host") from e
    addresses = list(dict.fromkeys(str(info[4][0]) for info in found))  # pragma: allowlist secret
    if not addresses or not all(address_allowed(a, host) for a in addresses):
        logger.warning("Refused outbound request: %s is private or internal", host)
        raise BlockedTargetError(
            "The URL points to a private or internal address. "
            "An operator can permit it with OUTBOUND_PRIVATE_ALLOWLIST"
        )
    return addresses


class _PinnedTransport(httpx.AsyncHTTPTransport):
    """Connects only to the addresses that were checked, which defeats DNS rebinding."""

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.raw_host.decode("ascii")
        addresses = await resolve_target(request.url)
        extensions = dict(request.extensions)
        if not _is_address(host.strip("[]")):
            extensions["sni_hostname"] = host  # the certificate is for the name

        for address in addresses:
            pinned = httpx.Request(
                request.method,
                request.url.copy_with(host=address),
                headers=request.headers,  # including the original Host
                stream=request.stream,
                extensions=extensions,
            )
            try:
                return await super().handle_async_request(pinned)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                if address == addresses[-1]:
                    raise
        raise httpx.ConnectError("No address to connect to")


@asynccontextmanager
async def _time_left(deadline: float) -> AsyncIterator[None]:
    try:
        async with asyncio.timeout_at(deadline):
            yield
    except TimeoutError as e:
        raise httpx.ReadTimeout("The request took too long") from e


@asynccontextmanager
async def guarded_stream(
    method: str, url: str, *, timeout: float, max_bytes: int, headers: dict | None = None, **kwargs
) -> AsyncIterator[tuple[int, AsyncIterator[bytes]]]:
    """The status and the body of one request, without redirects or proxies.

    ``timeout`` limits the whole exchange. Each step has its own timer for it, because the
    file proxies start a download in one task and read it in another.
    """
    deadline = asyncio.get_running_loop().time() + timeout
    async with httpx.AsyncClient(
        transport=_PinnedTransport(), timeout=timeout, follow_redirects=False, trust_env=False
    ) as client:
        headers = {**(headers or {}), "Accept-Encoding": "identity"}
        request = client.build_request(method, url, headers=headers, **kwargs)
        async with _time_left(deadline):
            response = await client.send(request, stream=True)  # pragma: allowlist secret
        try:
            yield response.status_code, _limited_chunks(response, max_bytes, deadline)
        finally:
            await response.aclose()


async def _limited_chunks(
    response: httpx.Response, max_bytes: int, deadline: float
) -> AsyncIterator[bytes]:
    # A small compressed body can expand to far more than the limit.
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        raise ResponseRefusedError("The response has an unexpected encoding")
    size = 0
    chunks = response.aiter_raw()
    while True:  # pragma: allowlist secret
        async with _time_left(deadline):
            chunk = await anext(chunks, None)
        if chunk is None:
            return
        size += len(chunk)
        if size > max_bytes:
            raise ResponseRefusedError(f"The response is larger than {max_bytes} bytes")
        yield chunk


async def guarded_fetch(
    method: str, url: str, *, timeout: float = 10, max_bytes: int = 1024 * 1024, **kwargs
) -> httpx.Response:
    """The complete response, for small documents."""
    async with guarded_stream(method, url, timeout=timeout, max_bytes=max_bytes, **kwargs) as (
        status,
        chunks,
    ):
        return httpx.Response(status, content=b"".join([chunk async for chunk in chunks]))
