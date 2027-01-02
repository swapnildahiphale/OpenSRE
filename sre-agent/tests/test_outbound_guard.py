"""SSRF guard: address policy, DNS pinning, redirects, time and size limits."""

import asyncio
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import outbound_guard as og
import pytest

REPO = Path(__file__).parents[2]
CASES = json.loads((REPO / "test-infra/outbound_guard_cases.json").read_text())


@pytest.fixture
def server(monkeypatch):
    """A loopback server that ``respond`` can change, permitted by the allowlist."""

    class Handler(BaseHTTPRequestHandler):
        hits = []
        respond = staticmethod(lambda h: h.reply(200, b"ok"))

        def do_GET(self):
            self.hits.append(self)
            type(self).respond(self)

        def reply(self, status, body=b"", **headers):
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            for name, value in headers.items():
                self.send_header(name.replace("_", "-"), value)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.daemon_threads = True  # pragma: allowlist secret
    threading.Thread(target=httpd.serve_forever, daemon=True).start()  # pragma: allowlist secret
    monkeypatch.setenv("OUTBOUND_PRIVATE_ALLOWLIST", "127.0.0.1")
    Handler.url = f"http://127.0.0.1:{httpd.server_port}"
    Handler.port = httpd.server_port
    yield Handler
    httpd.shutdown()
    httpd.server_close()


def _dns(monkeypatch, *answers):
    """Each lookup gets the next answer. Returns the names that were looked up."""
    looked_up = []
    remaining = list(answers)

    async def getaddrinfo(self, host, port, **kwargs):  # pragma: allowlist secret
        looked_up.append(host)
        return [(2, 1, 6, "", (address, port)) for address in remaining.pop(0)]

    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", getaddrinfo)  # pragma: allowlist secret
    return looked_up


def _fetch(url, **kwargs):
    return asyncio.run(og.guarded_fetch("GET", url, **kwargs))


def test_config_service_has_the_same_guard():
    copy = REPO / "config_service/src/core/outbound_guard.py"
    assert copy.read_text() == Path(og.__file__).read_text()


@pytest.mark.parametrize("case", CASES["addresses"], ids=str)
def test_address_policy(case, monkeypatch):
    monkeypatch.setenv("OUTBOUND_PRIVATE_ALLOWLIST", case.get("allowlist", ""))
    allowed = og.address_allowed(case["address"], case.get("host", ""))
    assert allowed == (case["expect"] == "allow")


@pytest.mark.parametrize("url", [case["url"] for case in CASES["blocked_urls"]])
def test_blocked_urls(url):
    with pytest.raises(og.BlockedTargetError):
        asyncio.run(og.resolve_target(url))


def test_a_name_is_refused_when_any_of_its_addresses_is_private(monkeypatch):
    _dns(monkeypatch, ["8.8.8.8", "10.0.0.1"])
    with pytest.raises(og.BlockedTargetError):
        _fetch("http://mixed.example/")


def test_connects_to_the_address_that_was_checked(server, monkeypatch):
    monkeypatch.setenv("OUTBOUND_PRIVATE_ALLOWLIST", "files.example")
    looked_up = _dns(monkeypatch, ["127.0.0.1"])
    response = _fetch(f"http://files.example:{server.port}/x")
    assert (response.status_code, response.text) == (200, "ok")
    assert looked_up == ["files.example"]
    assert server.hits[0].headers["Host"] == f"files.example:{server.port}"


def test_tries_the_next_address_when_one_does_not_answer(server, monkeypatch):
    monkeypatch.setenv("OUTBOUND_PRIVATE_ALLOWLIST", "files.example")
    _dns(monkeypatch, ["::1", "127.0.0.1"])
    assert _fetch(f"http://files.example:{server.port}/").text == "ok"


def test_tls_certificate_is_checked_against_the_name(monkeypatch):
    sent = []

    async def capture(self, request):
        sent.append(request)
        return httpx.Response(200, stream=httpx.ByteStream(b""))

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", capture)
    _dns(monkeypatch, ["8.8.8.8"])
    _fetch("https://files.example/x")
    assert sent[0].url == "https://8.8.8.8/x"
    assert sent[0].headers["Host"] == "files.example"
    assert sent[0].extensions["sni_hostname"] == "files.example"


def test_redirects_are_not_followed(server):
    server.respond = staticmethod(lambda h: h.reply(302, Location="/internal"))
    assert _fetch(server.url).status_code == 302
    assert len(server.hits) == 1


def test_proxy_settings_are_ignored(server, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:1")
    assert _fetch(server.url).text == "ok"


def test_response_size_is_limited(server):
    server.respond = staticmethod(lambda h: h.reply(200, b"x" * 101))
    with pytest.raises(og.ResponseRefusedError):
        _fetch(server.url, max_bytes=100)
    assert len(_fetch(server.url, max_bytes=101).content) == 101


def test_compressed_responses_are_refused(server):
    server.respond = staticmethod(lambda h: h.reply(200, b"\x1f\x8b", Content_Encoding="gzip"))
    with pytest.raises(og.ResponseRefusedError):
        _fetch(server.url)


def test_time_limit_covers_the_whole_exchange(server):
    def drip(handler):
        try:
            for _ in range(100):
                handler.wfile.write(b"X")  # an endless status line
                time.sleep(0.05)
        except OSError:
            pass

    server.respond = staticmethod(drip)
    started = time.monotonic()
    with pytest.raises(httpx.TimeoutException):
        _fetch(server.url, timeout=0.3)
    assert time.monotonic() - started < 2


def test_a_download_can_be_read_in_another_task(server):
    """The file proxies do this. The time limit must hold there and not cancel the first task."""

    def slow_body(handler):
        handler.send_response(200)
        handler.end_headers()
        try:
            for _ in range(100):
                handler.wfile.write(b"x")
                time.sleep(0.05)
        except OSError:
            pass

    server.respond = staticmethod(slow_body)

    async def download():
        async with og.guarded_stream("GET", server.url, timeout=0.4, max_bytes=1000) as (_, chunks):
            async for chunk in chunks:
                yield chunk

    async def run():
        chunks = download()
        assert await anext(chunks) == b"x"

        async def rest():
            async for _ in chunks:
                pass

        with pytest.raises(httpx.TimeoutException):
            await asyncio.create_task(rest())

    started = time.monotonic()
    asyncio.run(run())
    assert time.monotonic() - started < 2
