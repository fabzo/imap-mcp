"""Synthetic attachment fixtures; no real messages, files or credentials."""

import io
import struct
import sys
import zipfile

import pytest

from imap_mcp import attachment_text as extraction
from imap_mcp import office_text as office


def archive(parts: dict[str, str | bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, value in parts.items():
            z.writestr(name, value)
    return buf.getvalue()


def word_xml(text: str) -> str:
    return (
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>"
    )


def make_word(text: str = "Sample invoice") -> bytes:
    return archive({"word/document.xml": word_xml(text)})


def test_docx_and_filename_mime_fallback():
    sample = archive(
        {
            "word/document.xml": word_xml("Sample invoice"),
            "word/header1.xml": word_xml("Header"),
            "word/_rels/document.xml.rels": '<Relationship Target="https://example.invalid/"/>',
            "word/vbaProject.bin": b"ignored macro",
        }
    )
    result = extraction.extract_text(sample, "application/octet-stream", filename="fixture.DOCX")
    assert result["text"] == "Sample invoice\nHeader"
    assert result["extraction_method"] == "office"
    assert not result["truncated"]
    assert extraction.extract_text(sample, office.DOCX, 5)["truncated"]


def test_xlsx_shared_strings_inline_and_cached_formula():
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    sample = archive(
        {
            "xl/workbook.xml": f"<workbook {ns}/>",
            "xl/sharedStrings.xml": f"<sst {ns}><si><t>Amount</t></si></sst>",
            "xl/worksheets/sheet10.xml": f'<worksheet {ns}><sheetData><row><c t="inlineStr">'
            "<is><t>Later</t></is></c></row></sheetData></worksheet>",
            "xl/worksheets/sheet2.xml": f'<worksheet {ns}><sheetData><row><c t="s"><v>0</v></c>'
            "<c><f>DO_NOT_EXECUTE()</f><v>42</v></c></row></sheetData></worksheet>",
        }
    )
    result = extraction.extract_text(sample, office.XLSX)
    assert result["text"] == "[Worksheet 1]\nAmount\t42\n[Worksheet 2]\nLater"
    assert "DO_NOT_EXECUTE" not in result["text"]


def test_pptx_slides():
    ns = 'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'
    sample = archive(
        {
            "ppt/presentation.xml": '<p:presentation xmlns:p="urn:synthetic"/>',
            "ppt/slides/slide2.xml": f"<slide {ns}><a:p><a:r><a:t>Two</a:t></a:r></a:p></slide>",
            "ppt/slides/slide1.xml": f"<slide {ns}><a:p><a:r><a:t>One</a:t></a:r></a:p></slide>",
        }
    )
    assert extraction.extract_text(sample, office.PPTX)["text"] == "[Slide 1]\nOne\n[Slide 2]\nTwo"


@pytest.mark.parametrize("mime", [office.ODT, office.ODP])
def test_odf_text_and_presentation(mime):
    sample = archive(
        {
            "mimetype": mime,
            "content.xml": "<office:document-content "
            'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
            'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">'
            "<office:body><text:p>Text <text:span>fixture</text:span></text:p>"
            "</office:body></office:document-content>",
        }
    )
    assert extraction.extract_text(sample, mime)["text"] == "Text fixture"


def test_odf_spreadsheet_repeated_cells_not_exploded():
    sample = archive(
        {
            "mimetype": office.ODS,
            "content.xml": "<office:document-content "
            'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
            'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" '
            'xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0">'
            "<office:body><office:spreadsheet><table:table>"
            '<table:table-row table:number-rows-repeated="999999999">'
            '<table:table-cell table:number-columns-repeated="999999999">'
            '<text:p>Sample</text:p></table:table-cell><table:table-cell office:value="4"/>'
            "</table:table-row></table:table></office:spreadsheet></office:body>"
            "</office:document-content>",
        }
    )
    assert extraction.extract_text(sample, office.ODS)["text"] == "[Worksheet 1]\nSample\t4"


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
def test_office_entities_rejected_before_parse(encoding):
    payload = ('<!DOCTYPE x [<!ENTITY x SYSTEM "file:///etc/passwd">]>' + word_xml("&x;")).encode(
        encoding
    )
    with pytest.raises(ValueError, match="entities"):
        extraction.extract_text(archive({"word/document.xml": payload}), office.DOCX)


def test_archive_uncompressed_and_xml_limits(monkeypatch):
    with pytest.raises(ValueError, match="XML exceeds"):
        extraction.extract_text(make_word("X" * (office.MAX_XML_BYTES + 1)), office.DOCX)
    monkeypatch.setattr(office, "MAX_ARCHIVE_BYTES", 500)
    with pytest.raises(ValueError, match="uncompressed"):
        extraction.extract_text(
            archive({"word/document.xml": word_xml("X"), "unused": b"x" * 1000}), office.DOCX
        )


def test_duplicate_members_and_excess_entries(monkeypatch):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", word_xml("first"))
        with pytest.warns(UserWarning, match="Duplicate name"):
            z.writestr("word/document.xml", word_xml("second"))
    with pytest.raises(ValueError, match="duplicate"):
        extraction.extract_text(buf.getvalue(), office.DOCX)
    monkeypatch.setattr(office, "MAX_ENTRIES", 1)
    with pytest.raises(ValueError, match="too many"):
        extraction.extract_text(
            archive({"word/document.xml": word_xml("x"), "extra": "x"}), office.DOCX
        )


def test_depth_and_legacy_file_rejected():
    text = "<x>" * (office.MAX_DEPTH + 1) + "</x>" * (office.MAX_DEPTH + 1)
    with pytest.raises(ValueError, match="structure"):
        extraction.extract_text(archive({"word/document.xml": text}), office.DOCX)
    with pytest.raises(ValueError, match="unsupported"):
        extraction.extract_text(b"legacy unsupported", "application/msword")


def png_header(width: int, height: int) -> bytes:
    return b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + struct.pack(">II", width, height) + bytes(9)


def test_ocr_header_limits_and_sanitized_process(monkeypatch, tmp_path):
    parser = tmp_path / "synthetic-tesseract"
    parser.write_text(
        f"#!{sys.executable}\n"
        + """
import os, sys
assert sys.argv[1:] == ['stdin', 'stdout', '-l', 'eng+deu']
assert sys.stdin.buffer.read().startswith(b'\\x89PNG')
assert 'IMAP_MCP_HTTP_TOKEN' not in os.environ
assert 'ALPHA_PW' not in os.environ
assert os.environ['OMP_THREAD_LIMIT'] == '1'
print('OCR fixture', end='')
"""
    )
    parser.chmod(0o700)
    monkeypatch.setenv("IMAP_MCP_HTTP_TOKEN", "synthetic-secret")
    monkeypatch.setenv("ALPHA_PW", "synthetic-password")
    monkeypatch.setattr(extraction.shutil, "which", lambda _: str(parser))
    assert extraction.extract_text(png_header(640, 480), "image/png")["text"] == "OCR fixture"
    with pytest.raises(ValueError, match="pixel limit"):
        extraction.extract_text(png_header(8000, 8000), "image/png")
    with pytest.raises(ValueError, match="signature"):
        extraction.extract_text(b"not png", "image/png")


def test_jpeg_pixel_header_validation():
    jpeg = b"\xff\xd8\xff\xc0\x00\x0b\x08" + struct.pack(">HH", 200, 300) + b"\x01\x01\x11\x00"
    jpeg += b"\xff\xda"
    assert extraction._image_dimensions(jpeg, "image/jpeg") == (300, 200)
    with pytest.raises(ValueError, match="signature"):
        extraction._image_dimensions(b"not jpeg", "image/jpeg")


def test_scanned_pdf_bounded_fallback(monkeypatch):
    calls = []

    def run(argv, payload, deadline, limit, description):
        calls.append((argv, deadline))
        if argv[0] == "pdftotext":
            return b"\x0c\n", False
        if argv[0] == "pdfinfo":
            return b"Pages: 12\n", False
        if argv[0] == "pdftoppm":
            return png_header(300, 200), False
        assert argv[0] == "tesseract"
        return b"scan text", False

    monkeypatch.setattr(extraction.shutil, "which", lambda name: name)
    monkeypatch.setattr(extraction, "_run_local", run)
    result = extraction.extract_text(b"%PDF-1.7 synthetic", "application/pdf")
    assert result["extraction_method"] == "pdf-ocr"
    assert result["ocr_pages_processed"] == 3
    assert result["pdf_page_limit"] == 3 and result["truncated"]
    assert result["text"].count("scan text") == 3
    assert len({deadline for _, deadline in calls}) == 1
    assert len([a for a, _ in calls if a[0] == "pdftoppm"]) == 3


def test_missing_ocr_support_is_explicit(monkeypatch):
    monkeypatch.setattr(extraction.shutil, "which", lambda _: None)
    with pytest.raises(RuntimeError, match="tesseract"):
        extraction.extract_text(png_header(300, 200), "image/png")


def test_concurrent_extraction_is_refused_and_slot_released():
    assert extraction._EXTRACTION_SLOT.acquire(blocking=False)
    try:
        with pytest.raises(ValueError, match="in progress"):
            extraction.extract_text(b"test", "text/plain")
    finally:
        extraction._EXTRACTION_SLOT.release()
    with pytest.raises(ValueError, match="unsupported"):
        extraction.extract_text(b"test", "unsupported/mime")
    assert extraction.extract_text(b"test", "text/plain")["text"] == "test"
