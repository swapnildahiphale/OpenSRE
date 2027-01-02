"""Attachment downloads and the file proxies in both servers use the outbound guard."""

import asyncio
import importlib

import attachment_urls
import httpx
import pytest
import server_simple
from fastapi.testclient import TestClient

SECRET = b"internal-secret-value"
URL = "https://files.slack.com/f"


@pytest.fixture
def file_host(monkeypatch):
    """Answers requests that pass the address check. ``address`` is what the host resolves to."""

    class Host:
        address = "8.8.8.8"
        status, body = 200, b"file content"
        seen = []

    async def getaddrinfo(self, host, port, **kwargs):  # pragma: allowlist secret
        return [(2, 1, 6, "", (Host.address, port))]

    async def handle(self, request):
        Host.seen.append(request)
        return httpx.Response(Host.status, stream=httpx.ByteStream(Host.body))

    monkeypatch.delenv("OUTBOUND_PRIVATE_ALLOWLIST", raising=False)
    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", getaddrinfo)  # pragma: allowlist secret
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    return Host


def _token(name="report.txt"):
    return {
        "download_url": URL,
        "auth_header": "Bearer slack",
        "filename": name,
        "created_at": 9e12,
        "expires_at": 9e12,
    }


def _download(tmp_path, monkeypatch):
    monkeypatch.setitem(server_simple._file_download_tokens, "tok", _token())
    asyncio.run(
        server_simple._download_file_attachments(
            [{"token": "tok", "filename": "report.txt"}], tmp_path
        )
    )
    return {p.name: p.read_text() for p in (tmp_path / "attachments").iterdir()}


def test_download_saves_the_file(file_host, tmp_path, monkeypatch):
    assert _download(tmp_path, monkeypatch) == {"report.txt": "file content"}
    assert file_host.seen[0].headers["Authorization"] == "Bearer slack"
    assert file_host.seen[0].url.host == "8.8.8.8"


@pytest.mark.parametrize("address", ["169.254.169.254", "127.0.0.1", "10.0.0.1", "::1"])
def test_an_allowed_host_that_resolves_inside_is_refused(file_host, tmp_path, monkeypatch, address):
    file_host.address = address
    files = _download(tmp_path, monkeypatch)
    assert list(files) == ["report.txt.error"]
    assert "OUTBOUND_PRIVATE_ALLOWLIST" in files["report.txt.error"]
    assert file_host.seen == []


def test_an_operator_can_permit_an_internal_file_host(file_host, tmp_path, monkeypatch):
    file_host.address = "10.0.0.1"
    monkeypatch.setenv("OUTBOUND_PRIVATE_ALLOWLIST", "files.slack.com")
    assert _download(tmp_path, monkeypatch) == {"report.txt": "file content"}


@pytest.mark.parametrize("status", [302, 404, 500])
def test_other_answers_are_not_saved_or_repeated(file_host, tmp_path, monkeypatch, status):
    file_host.status, file_host.body = status, SECRET
    files = _download(tmp_path, monkeypatch)
    assert list(files) == ["report.txt.error"]
    assert SECRET.decode() not in files["report.txt.error"]
    assert len(file_host.seen) == 1


def test_a_file_over_the_limit_leaves_no_partial_file(file_host, tmp_path, monkeypatch):
    monkeypatch.setattr(attachment_urls, "MAX_ATTACHMENT_BYTES", 5)
    files = _download(tmp_path, monkeypatch)
    assert list(files) == ["report.txt.error"]
    assert "larger than 5 bytes" in files["report.txt.error"]


@pytest.fixture(params=["server", "server_simple"])
def proxy(request, monkeypatch):
    import sandbox_manager

    monkeypatch.setenv("SANDBOX_TOKEN_SECRET", "unit-test-sandbox-token-secret-0123456789")
    monkeypatch.setenv("INVESTIGATE_AUTH_TOKEN", "unit-test-investigate-token-0123456789")
    monkeypatch.setattr(sandbox_manager.SandboxManager, "_load_k8s_config", lambda self: None)
    module = importlib.import_module(request.param)

    def get(**token):
        monkeypatch.setitem(module._file_download_tokens, "tok", _token() | token)
        return TestClient(module.app).get("/proxy/files/tok")

    return get


def test_file_proxies_stream_the_file(file_host, proxy):
    response = proxy()
    assert (response.status_code, response.content) == (200, b"file content")


def test_file_proxies_refuse_an_internal_address(file_host, proxy):
    file_host.address = "169.254.169.254"
    response = proxy()
    assert response.status_code == 502
    assert "OUTBOUND_PRIVATE_ALLOWLIST" in response.text
    assert file_host.seen == []


def test_file_proxies_refuse_a_host_that_is_not_listed(file_host, proxy):
    assert proxy(download_url="https://attacker.example/f").status_code == 502
    assert file_host.seen == []


def test_file_proxies_do_not_repeat_an_error_body(file_host, proxy):
    file_host.status, file_host.body = 500, SECRET
    response = proxy()
    assert response.status_code == 502
    assert SECRET not in response.content
