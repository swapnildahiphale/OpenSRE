"""Smoke checks for security-pinned transitive dependencies."""

from __future__ import annotations

from importlib.metadata import version
from packaging.version import Version


def test_pypdf_meets_advisory_floor() -> None:
    assert Version(version("pypdf")) >= Version("7.2.0")


def test_oauthlib_meets_advisory_floor() -> None:
    assert Version(version("oauthlib")) >= Version("4.0.1")


def test_pypdf_reads_minimal_document() -> None:
    from io import BytesIO

    from pypdf import PdfReader

    # Smallest valid PDF: one empty page.
    payload = b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n3 0 obj<</Type/Page/MediaBox[0 0 3 3]/Parent 2 0 R>>endobj\nxref\n0 4\n0000000000 65535 f \n0000000009 00000 n \n0000000052 00000 n \n0000000101 00000 n \ntrailer<</Size 4/Root 1 0 R>>\nstartxref\n149\n%%EOF\n"
    reader = PdfReader(BytesIO(payload))
    assert len(reader.pages) == 1


def test_oauthlib_device_grant_imports() -> None:
    from oauthlib.oauth2.rfc8628.grant_types import DeviceCodeGrant

    assert DeviceCodeGrant is not None
