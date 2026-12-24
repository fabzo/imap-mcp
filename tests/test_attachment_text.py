from types import SimpleNamespace

import pytest

from imap_mcp import attachment_text, imap, server


def test_text_and_html():
    assert attachment_text.extract_text(b"hello world", "text/plain", 5)["text"] == "hello"
    assert attachment_text.extract_text(b"hello world", "text/plain", 5)["truncated"]
    result = attachment_text.extract_text(b"<p>Hello</p><script>hidden</script>", "text/html")
    assert "Hello" in result["text"] and "hidden" not in result["text"]


def test_limits_and_unsupported():
    with pytest.raises(ValueError, match="exceeds"):
        attachment_text.extract_text(b"x" * (attachment_text.MAX_BYTES + 1), "text/plain")
    with pytest.raises(ValueError, match="unsupported"):
        attachment_text.extract_text(b"unknown", "application/octet-stream")
    with pytest.raises(ValueError, match="signature"):
        attachment_text.extract_text(b"not pdf", "application/pdf")


def test_read_attachment(config, monkeypatch):
    message = SimpleNamespace(
        uid="1",
        attachments=[
            SimpleNamespace(
                filename="sample.txt", content_type="text/plain", payload=b"synthetic text"
            )
        ],
    )
    monkeypatch.setattr(imap, "_fetch_message", lambda *a, **kw: message)
    result = server.read_attachment("alpha", "1", 0, "INBOX")
    assert result["text"] == "synthetic text" and result["account"] == "alpha"
    assert result["filename"] == "sample.txt"
    assert "path" not in result
    with pytest.raises(Exception, match="disabled"):
        server.read_attachment("off", "1", 0, "INBOX")


def test_read_attachment_generic_mime_uses_filename(config, monkeypatch):
    import io
    import zipfile

    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr(
            "word/document.xml",
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:body><w:p><w:r><w:t>synthetic Office text</w:t></w:r></w:p></w:body>"
            "</w:document>",
        )
    message = SimpleNamespace(
        uid="1",
        attachments=[
            SimpleNamespace(
                filename="sample.docx",
                content_type="application/octet-stream",
                payload=data.getvalue(),
            )
        ],
    )
    monkeypatch.setattr(imap, "_fetch_message", lambda *a, **kw: message)
    result = server.read_attachment("alpha", "1", 0, "INBOX")
    assert result["text"] == "synthetic Office text"
    assert result["extraction_method"] == "office"


def test_pdf_extraction_command_is_local_and_bounded(monkeypatch, tmp_path):
    import sys

    parser = tmp_path / "synthetic-pdftotext"
    parser.write_text(
        f"#!{sys.executable}\n"
        + """
import os, sys
assert sys.argv[-2:] == ["-", "-"]
assert sys.stdin.buffer.read() == b"%PDF-1.7 synthetic"
assert "IMAP_MCP_HTTP_TOKEN" not in os.environ
assert "ALPHA_PW" not in os.environ
print("synthetic pdf result", end="")
"""
    )
    parser.chmod(0o700)
    monkeypatch.setenv("IMAP_MCP_HTTP_TOKEN", "synthetic-secret")
    monkeypatch.setenv("ALPHA_PW", "synthetic-password")
    monkeypatch.setattr(attachment_text.shutil, "which", lambda _: str(parser))
    assert (
        attachment_text.extract_text(b"%PDF-1.7 synthetic", "application/pdf")["text"]
        == "synthetic pdf result"
    )


def test_pdf_output_and_timeout_limits(monkeypatch, tmp_path):
    import sys

    parser = tmp_path / "synthetic-pdftotext"
    parser.write_text(f"#!{sys.executable}\nprint('x' * 1000000)\n")
    parser.chmod(0o700)
    monkeypatch.setattr(attachment_text.shutil, "which", lambda _: str(parser))
    monkeypatch.setattr(attachment_text, "MAX_PDF_OUTPUT", 128)
    result = attachment_text.extract_text(b"%PDF-1.7 synthetic", "application/pdf")
    assert result["truncated"] and len(result["text"]) == 128
    parser.write_text(f"#!{sys.executable}\nimport time; time.sleep(20)\n")
    parser.chmod(0o700)
    monkeypatch.setattr(attachment_text, "PDF_TIMEOUT", 0.1)
    with pytest.raises(ValueError, match="timed out"):
        attachment_text.extract_text(b"%PDF-1.7 synthetic", "application/pdf")


def test_attachment_retrieval_refuses_oversized_message(config, monkeypatch):
    from contextlib import contextmanager

    from imap_mcp import accounts

    class Box:
        def fetch(self, *args, **kwargs):
            if not kwargs.get("headers_only"):
                pytest.fail("oversized message must not be fetched in full")
            return iter([SimpleNamespace(size_rfc822=30 * 1024 * 1024)])

    @contextmanager
    def open_box(*args, **kwargs):
        yield Box()

    monkeypatch.setattr(imap, "open_box", open_box)
    with pytest.raises(ValueError, match="message size"):
        imap.attachment_payload(accounts.get_account("alpha"), "1", 0, "INBOX", 100)
