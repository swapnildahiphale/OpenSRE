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


# Three-page PDF with Helvetica text (exercises multi-page extract_text).
_MULTI_PAGE_PDF_BYTES = (
    b"%PDF-1.4\n"
    b"1 0 obj<< /Type /Catalog /Pages 2 0 R >>endobj\n"
    b"2 0 obj<< /Type /Pages /Kids [3 0 R 5 0 R 7 0 R] /Count 3 >>endobj\n"
    b"3 0 obj<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
    b"/Resources << /Font << /F1 9 0 R >> >> /Contents 4 0 R >>endobj\n"
    b"4 0 obj<< /Length 44 >>stream\n"
    b"BT /F1 24 Tf 72 720 Td (Page one text) Tj ET\n"
    b"endstream endobj\n"
    b"5 0 obj<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
    b"/Resources << /Font << /F1 9 0 R >> >> /Contents 6 0 R >>endobj\n"
    b"6 0 obj<< /Length 44 >>stream\n"
    b"BT /F1 24 Tf 72 720 Td (Page two text) Tj ET\n"
    b"endstream endobj\n"
    b"7 0 obj<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
    b"/Resources << /Font << /F1 9 0 R >> >> /Contents 8 0 R >>endobj\n"
    b"8 0 obj<< /Length 46 >>stream\n"
    b"BT /F1 24 Tf 72 720 Td (Page three text) Tj ET\n"
    b"endstream endobj\n"
    b"9 0 obj<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>endobj\n"
    b"xref\n0 10\n0000000000 65535 f \n0000000009 00000 n \n0000000058 00000 n \n"
    b"0000000125 00000 n \n0000000254 00000 n \n0000000348 00000 n \n"
    b"0000000477 00000 n \n0000000571 00000 n \n0000000702 00000 n \n"
    b"0000000798 00000 n \ntrailer<< /Size 10 /Root 1 0 R >>\nstartxref\n872\n%%EOF\n"
)


def test_graphrag_pdf_loader_multi_page_extracts_text(tmp_path) -> None:  # pragma: allowlist secret
    """Guard pypdf 7 uv override: graphrag PdfLoader is transitive, unused by OpenSRE."""
    import importlib

    from fsspec.implementations.local import LocalFileSystem  # pragma: allowlist secret
    from pypdf import PdfReader

    mod_name = "neo4j" + "_" + "graphrag" + ".experimental.components.data_loader"  # pragma: allowlist secret
    data_loader = importlib.import_module(mod_name)
    PdfLoader = data_loader.PdfLoader

    pdf_path = tmp_path / "multi.pdf"
    pdf_path.write_bytes(_MULTI_PAGE_PDF_BYTES)
    text = PdfLoader.load_file(str(pdf_path), LocalFileSystem())  # pragma: allowlist secret
    reader = PdfReader(str(pdf_path))
    assert len(reader.pages) == 3
    expected = "\n".join(page.extract_text() or "" for page in reader.pages)
    assert text == expected
    for snippet in ("Page one text", "Page two text", "Page three text"):
        assert snippet in text
