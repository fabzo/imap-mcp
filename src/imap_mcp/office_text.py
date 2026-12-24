"""Bounded extraction of text stored directly in Open XML / ODF parts.

No archive member is written to disk, no relationship is followed, and no
macros, formulas, embedded objects, or external entities are executed.
"""

from __future__ import annotations

import io
import re
import xml.etree.ElementTree as ET
import zipfile

MAX_ENTRIES = 1500
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_XML_BYTES = 2 * 1024 * 1024
MAX_TOTAL_XML_BYTES = 8 * 1024 * 1024
MAX_XML_NODES = 100_000
MAX_DEPTH = 64
MAX_PARTS = 100

DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
ODT = "application/vnd.oasis.opendocument.text"
ODS = "application/vnd.oasis.opendocument.spreadsheet"
ODP = "application/vnd.oasis.opendocument.presentation"
FORMATS = {DOCX, XLSX, PPTX, ODT, ODS, ODP}

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
ODF_TEXT = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"
ODF_OFFICE = "{urn:oasis:names:tc:opendocument:xmlns:office:1.0}"
ODF_TABLE = "{urn:oasis:names:tc:opendocument:xmlns:table:1.0}"


class _Text:
    def __init__(self, limit: int):
        self.limit = limit
        self.length = 0
        self.truncated = False
        self.chunks: list[str] = []

    def append(self, text: str) -> None:
        room = self.limit - self.length
        if len(text) > room:
            self.truncated = True
        if room > 0 and text:
            self.chunks.append(text[:room])
            self.length += min(room, len(text))

    def line(self, text: str) -> None:
        if text:
            self.append(text)
            self.append("\n")

    def result(self) -> tuple[str, bool]:
        return "".join(self.chunks).rstrip(), self.truncated


class _Parts:
    def __init__(self, archive: zipfile.ZipFile):
        self.archive = archive
        self.remaining = MAX_TOTAL_XML_BYTES
        infos = archive.infolist()
        if len(infos) > MAX_ENTRIES:
            raise ValueError("office archive has too many members")
        if sum(info.file_size for info in infos) > MAX_ARCHIVE_BYTES:
            raise ValueError("office archive exceeds its uncompressed size limit")
        self.infos: dict[str, zipfile.ZipInfo] = {}
        for info in infos:
            name = info.filename
            if name in self.infos:
                raise ValueError("office archive contains duplicate member names")
            if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                raise ValueError("unsupported office archive compression")
            if info.flag_bits & 1:
                raise ValueError("encrypted office archive is unsupported")
            self.infos[name] = info

    def xml(self, name: str) -> ET.Element:
        if name not in self.infos:
            raise ValueError("required office document part is missing")
        info = self.infos[name]
        limit = min(MAX_XML_BYTES, self.remaining)
        if info.file_size > limit:
            raise ValueError("office XML exceeds its extraction size limit")
        with self.archive.open(info) as member:
            data = member.read(limit + 1)
        if len(data) > limit or len(data) != info.file_size:
            raise ValueError("office XML exceeds its extraction size limit")
        self.remaining -= len(data)
        try:
            # OOXML/ODF normally use UTF-8. Also accept explicitly BOM-marked
            # UTF-16, checking the decoded XML for declarations before parsing.
            encoding = "utf-16" if data[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig"
            xml = data.decode(encoding)
        except UnicodeError as exc:
            raise ValueError("unsupported office XML encoding") from exc
        if "\x00" in xml or re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", xml, re.IGNORECASE):
            raise ValueError("office XML declarations/entities are not allowed")
        try:
            depth = count = 0
            stream = ET.iterparse(io.StringIO(xml), events=("start", "end"))
            for event, _element in stream:
                if event == "start":
                    depth += 1
                    count += 1
                    if depth > MAX_DEPTH or count > MAX_XML_NODES:
                        raise ValueError("office XML exceeds its structure limit")
                else:
                    depth -= 1
            return stream.root
        except ET.ParseError as exc:
            raise ValueError("malformed office XML") from exc

    def numbered(self, pattern: str) -> list[str]:
        found = [(int(m[1]), name) for name in self.infos if (m := re.fullmatch(pattern, name))]
        return [name for _, name in sorted(found)]


def _word(parts: _Parts, output: _Text) -> None:
    names = ["word/document.xml"] + parts.numbered(r"word/header(\d{1,5})\.xml")
    names += parts.numbered(r"word/footer(\d{1,5})\.xml")
    names += [p for p in ("word/footnotes.xml", "word/endnotes.xml") if p in parts.infos]
    for name in names[:MAX_PARTS]:
        root = parts.xml(name)
        if name == "word/document.xml" and root.tag != W + "document":
            raise ValueError("invalid DOCX document part")
        for paragraph in root.iter(W + "p"):
            output.line("".join(node.text or "" for node in paragraph.iter(W + "t")))
            if output.truncated:
                return
    output.truncated |= len(names) > MAX_PARTS


def _slides(parts: _Parts, output: _Text) -> None:
    names = parts.numbered(r"ppt/slides/slide(\d{1,5})\.xml")
    if not names or "ppt/presentation.xml" not in parts.infos:
        raise ValueError("required PPTX slide parts are missing")
    for index, name in enumerate(names[:MAX_PARTS], 1):
        output.line(f"[Slide {index}]")
        for paragraph in parts.xml(name).iter(A + "p"):
            output.line("".join(node.text or "" for node in paragraph.iter(A + "t")))
            if output.truncated:
                return
    output.truncated |= len(names) > MAX_PARTS


def _spreadsheet(parts: _Parts, output: _Text) -> None:
    names = parts.numbered(r"xl/worksheets/sheet(\d{1,5})\.xml")
    if not names or "xl/workbook.xml" not in parts.infos:
        raise ValueError("required XLSX worksheet parts are missing")
    shared: list[str] = []
    if "xl/sharedStrings.xml" in parts.infos:
        for item in parts.xml("xl/sharedStrings.xml").iter(S + "si"):
            shared.append("".join(node.text or "" for node in item.iter(S + "t")))
    for index, name in enumerate(names[:MAX_PARTS], 1):
        output.line(f"[Worksheet {index}]")
        for row in parts.xml(name).iter(S + "row"):
            cells: list[str] = []
            row_length = 0
            for cell in row.findall(S + "c"):
                typ = cell.attrib.get("t", "n")
                value = cell.findtext(S + "v", "")
                if typ == "inlineStr":
                    value = "".join(node.text or "" for node in cell.iter(S + "t"))
                elif typ == "s":
                    if not re.fullmatch(r"\d{1,9}", value) or int(value) >= len(shared):
                        raise ValueError("invalid XLSX shared string reference")
                    value = shared[int(value)]
                # Formula elements are deliberately ignored; only cached values
                # are read. Nothing is evaluated or fetched from relationships.
                cells.append(value)
                row_length += len(value) + 1
                if row_length > output.limit:
                    output.truncated = True
                    break
            output.line("\t".join(cells))
            if output.truncated:
                return
    output.truncated |= len(names) > MAX_PARTS


def _odf(parts: _Parts, output: _Text, mime: str) -> None:
    if "mimetype" not in parts.infos:
        raise ValueError("required ODF mimetype is missing")
    info = parts.infos["mimetype"]
    if info.file_size > 256 or parts.archive.read(info) != mime.encode("ascii"):
        raise ValueError("attachment does not match the ODF type")
    root = parts.xml("content.xml")
    body = root.find(ODF_OFFICE + "body")
    if root.tag != ODF_OFFICE + "document-content" or body is None:
        raise ValueError("invalid ODF document part")
    if mime == ODS:
        for index, table in enumerate(body.iter(ODF_TABLE + "table"), 1):
            output.line(f"[Worksheet {index}]")
            for row in table.iter(ODF_TABLE + "table-row"):
                # Repeated-row/cell count attributes are deliberately not expanded.
                cells = []
                for cell in row.findall(ODF_TABLE + "table-cell"):
                    value = " ".join("".join(p.itertext()) for p in cell.iter(ODF_TEXT + "p"))
                    cells.append(value or cell.attrib.get(ODF_OFFICE + "value", ""))
                output.line("\t".join(cells))
                if output.truncated:
                    return
    else:
        for node in body.iter():
            if node.tag in (ODF_TEXT + "p", ODF_TEXT + "h"):
                output.line("".join(node.itertext()))
                if output.truncated:
                    return


def extract_office(payload: bytes, mime: str, limit: int) -> tuple[str, bool]:
    if not payload.startswith(b"PK\x03\x04"):
        raise ValueError("attachment does not have an office archive signature")
    output = _Text(limit)
    try:
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            parts = _Parts(archive)
            if mime == DOCX:
                _word(parts, output)
            elif mime == PPTX:
                _slides(parts, output)
            elif mime == XLSX:
                _spreadsheet(parts, output)
            else:
                _odf(parts, output, mime)
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, OSError) as exc:
        raise ValueError("invalid or unsupported office archive") from exc
    return output.result()
