"""Bounded local text extraction for explicitly selected mail attachments."""

from __future__ import annotations

import os
import selectors
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import suppress
from pathlib import PurePath

from . import office_text
from .textify import html_to_text

MAX_BYTES = 5 * 1024 * 1024
MAX_CHARS = 24_000
MAX_PDF_PAGES = 30
MAX_OCR_PDF_PAGES = 3
PDF_TIMEOUT = 10
MAX_PDF_OUTPUT = MAX_CHARS * 4 + 65_536
MAX_RASTER_OUTPUT = 8 * 1024 * 1024
MAX_IMAGE_PIXELS = 8_000_000
MAX_IMAGE_SIDE = 8_192

# Do not use preexec_fn: MCP can run tools from worker threads. A fresh
# isolated Python process sets hard limits, then replaces itself with the
# fixed parser binary. Linux RLIMIT_AS confines memory even outside systemd.
_PARSER_LAUNCHER = """
import os, resource, sys
resource.setrlimit(resource.RLIMIT_CPU, (10, 10))
resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
if sys.platform.startswith('linux'):
    resource.setrlimit(resource.RLIMIT_AS, (256 * 1024 * 1024, 256 * 1024 * 1024))
os.execv(sys.argv[1], sys.argv[1:])
"""

_EXTRACTION_SLOT = threading.BoundedSemaphore(1)

_EXTENSION_MIME = {
    ".docx": office_text.DOCX,
    ".xlsx": office_text.XLSX,
    ".pptx": office_text.PPTX,
    ".odt": office_text.ODT,
    ".ods": office_text.ODS,
    ".odp": office_text.ODP,
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".jpe": "image/jpeg",
    ".txt": "text/plain",
    ".csv": "text/csv",
    ".ics": "text/calendar",
    ".html": "text/html",
    ".htm": "text/html",
}


def _kill_parser(process: subprocess.Popen) -> None:
    # Linux can terminate any native helper in the parser process group.
    # The macOS development sandbox can deny process-group signals; fall
    # back to terminating the parser itself. No shell is ever spawned.
    if sys.platform.startswith("linux"):
        try:
            os.killpg(process.pid, signal.SIGKILL)
            return
        except (PermissionError, ProcessLookupError):
            pass
    with suppress(ProcessLookupError):
        process.kill()


def _run_local(
    argv: list[str], payload: bytes, deadline: float, limit: int, description: str
) -> tuple[bytes, bool]:
    """Use anonymous seekable stdin and bounded stdout, never caller-controlled paths."""
    if time.monotonic() >= deadline:
        raise ValueError(f"{description} timed out")
    if os.name != "posix":
        raise RuntimeError("native attachment extraction requires a POSIX host")
    output = bytearray()
    truncated = False
    with tempfile.TemporaryFile() as source:
        source.write(payload)
        source.seek(0)
        with subprocess.Popen(
            [sys.executable, "-I", "-c", _PARSER_LAUNCHER, *argv],
            stdin=source,
            start_new_session=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            # Never expose bearer tokens or mailbox secrets to native parsers.
            # Single OCR worker also bounds CPU/memory consumption.
            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C", "OMP_THREAD_LIMIT": "1"},
        ) as process:
            try:
                assert process.stdout is not None
                with selectors.DefaultSelector() as selector:
                    selector.register(process.stdout, selectors.EVENT_READ)
                    while True:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0 or not selector.select(remaining):
                            raise TimeoutError(f"{description} timed out")
                        chunk = os.read(process.stdout.fileno(), 8192)
                        if not chunk:
                            break
                        room = limit - len(output)
                        output.extend(chunk[:room])
                        if len(chunk) > room:
                            truncated = True
                            _kill_parser(process)
                            break
                if (
                    not truncated
                    and process.wait(timeout=max(0.01, deadline - time.monotonic())) != 0
                ):
                    raise ValueError(f"{description} failed")
            except (TimeoutError, subprocess.TimeoutExpired) as exc:
                _kill_parser(process)
                raise ValueError(f"{description} timed out") from exc
            finally:
                if process.poll() is None:
                    _kill_parser(process)
                process.wait()
    return bytes(output), truncated


def _image_dimensions(payload: bytes, mime: str) -> tuple[int, int]:
    """Validate supported raster signatures and dimensions before native decoding."""
    if mime == "image/png":
        if (
            len(payload) < 33
            or payload[:8] != b"\x89PNG\r\n\x1a\n"
            or payload[8:16] != b"\x00\x00\x00\rIHDR"
        ):
            raise ValueError("attachment does not have a PNG signature/header")
        width, height = struct.unpack_from(">II", payload, 16)
    else:
        if not payload.startswith(b"\xff\xd8"):
            raise ValueError("attachment does not have a JPEG signature")
        offset = 2
        width = height = 0
        seen_size = False
        while offset < len(payload):
            if payload[offset] != 0xFF:
                raise ValueError("malformed JPEG segment")
            while offset < len(payload) and payload[offset] == 0xFF:
                offset += 1
            if offset >= len(payload):
                break
            marker = payload[offset]
            offset += 1
            if marker == 0xDA:  # start of compressed scan data
                break
            if marker == 0xD9:
                break
            if marker == 0x01 or 0xD0 <= marker <= 0xD7:
                continue
            if offset + 2 > len(payload):
                raise ValueError("malformed JPEG segment")
            size = struct.unpack_from(">H", payload, offset)[0]
            if size < 2 or offset + size > len(payload):
                raise ValueError("malformed JPEG segment size")
            if marker in (0xC0, 0xC1, 0xC2):
                if seen_size or size < 8:
                    raise ValueError("malformed JPEG frame")
                height, width = struct.unpack_from(">HH", payload, offset + 3)
                seen_size = True
            elif marker in (0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                raise ValueError("unsupported JPEG frame type")
            offset += size
    if (
        not 0 < width <= MAX_IMAGE_SIDE
        or not 0 < height <= MAX_IMAGE_SIDE
        or width * height > MAX_IMAGE_PIXELS
    ):
        raise ValueError("attachment image exceeds the pixel limit or has invalid dimensions")
    return width, height


def _image_ocr(payload: bytes, mime: str, deadline: float) -> tuple[str, bool]:
    _image_dimensions(payload, mime)
    binary = shutil.which("tesseract")
    if binary is None:
        raise RuntimeError("image OCR requires local tesseract and eng/deu language data")
    output, truncated = _run_local(
        [binary, "stdin", "stdout", "-l", "eng+deu"],
        payload,
        deadline,
        MAX_PDF_OUTPUT,
        "image OCR",
    )
    return output.decode("utf-8", errors="replace"), truncated


def _scanned_pdf_ocr(payload: bytes, deadline: float) -> tuple[str, bool, int]:
    """Fallback for PDFs with no text layer: at most three downscaled pages."""
    renderer = shutil.which("pdftoppm")
    if renderer is None or shutil.which("tesseract") is None:
        raise RuntimeError("scanned PDF OCR requires local pdftoppm and tesseract")
    # pdfinfo is used only to avoid trying to render non-existent pages and
    # to report truncation accurately. Allow a bounded amount of its output.
    inspector = shutil.which("pdfinfo")
    pages = MAX_OCR_PDF_PAGES
    known_pages: int | None = None
    if inspector is not None:
        info, _ = _run_local([inspector, "-"], payload, deadline, 65_536, "PDF inspection")
        for line in info.decode("utf-8", errors="replace").splitlines():
            if line.startswith("Pages:"):
                number = line.partition(":")[2].strip()
                if number.isascii() and number.isdigit() and len(number) <= 9:
                    known_pages = int(number)
                    pages = min(pages, known_pages)
                break
    output = []
    total = 0
    truncated = known_pages is None or known_pages > MAX_OCR_PDF_PAGES
    processed = 0
    for page in range(1, pages + 1):
        try:
            # With no output prefix (as opposed to a supplied path), one
            # selected page is sent to stdout. Never create caller-named files.
            bitmap, clipped = _run_local(
                [
                    renderer,
                    "-png",
                    "-scale-to",
                    "1800",
                    "-singlefile",
                    "-f",
                    str(page),
                    "-l",
                    str(page),
                    "-",
                ],
                payload,
                deadline,
                MAX_RASTER_OUTPUT,
                "PDF rasterization",
            )
            if clipped:
                raise ValueError("PDF raster exceeds the output limit")
            text, clipped = _image_ocr(bitmap, "image/png", deadline)
        except ValueError:
            if processed == 0:
                raise
            truncated = True
            break
        processed += 1
        text = f"[Page {page}]\n{text.strip()}\n"
        output.append(text)
        total += len(text)
        truncated |= clipped
        if total > MAX_CHARS:
            truncated = True
            break
    return "\n".join(output), truncated, processed


def _pdf_text(payload: bytes, deadline: float) -> tuple[str, bool]:
    if not payload.startswith(b"%PDF-"):
        raise ValueError("attachment does not have a PDF signature")
    binary = shutil.which("pdftotext")
    if binary is None:
        raise RuntimeError("PDF text extraction requires pdftotext (Poppler)")
    output, truncated = _run_local(
        [binary, "-f", "1", "-l", str(MAX_PDF_PAGES), "-enc", "UTF-8", "-", "-"],
        payload,
        deadline,
        MAX_PDF_OUTPUT,
        "PDF extraction",
    )
    return output.decode("utf-8", errors="replace"), truncated


def extract_text(
    payload: bytes, content_type: str, max_chars: int = MAX_CHARS, *, filename: str | None = None
) -> dict:
    """Never execute, retain, or send an attachment to external services."""
    if not _EXTRACTION_SLOT.acquire(blocking=False):
        raise ValueError("another attachment extraction is in progress; retry later")
    try:
        return _extract_text(payload, content_type, max_chars, filename=filename)
    finally:
        _EXTRACTION_SLOT.release()


def _extract_text(
    payload: bytes, content_type: str, max_chars: int, *, filename: str | None
) -> dict:
    if len(payload) > MAX_BYTES:
        raise ValueError(f"attachment exceeds the {MAX_BYTES}-byte extraction limit")
    mime = content_type.partition(";")[0].strip().lower()
    if mime in ("", "application/octet-stream", "application/zip") and filename:
        guessed = _EXTENSION_MIME.get(PurePath(filename).suffix.lower(), mime)
        if mime != "application/zip" or guessed in office_text.FORMATS:
            mime = guessed
    limit = min(MAX_CHARS, max(1, max_chars))
    truncated = False
    ocr_pages = None
    method = "text"
    deadline = time.monotonic() + PDF_TIMEOUT
    if mime in ("text/plain", "text/csv", "text/calendar", "text/html"):
        text = payload.decode("utf-8-sig", errors="replace")
        if mime == "text/html":
            text = html_to_text(text)
    elif mime in office_text.FORMATS:
        text, truncated = office_text.extract_office(payload, mime, limit)
        method = "office"
    elif mime in ("image/png", "image/jpeg"):
        text, truncated = _image_ocr(payload, mime, deadline)
        method = "ocr"
    elif mime == "application/pdf":
        text, truncated = _pdf_text(payload, deadline)
        method = "pdf-text"
        if not text.strip() and not truncated:
            text, truncated, ocr_pages = _scanned_pdf_ocr(payload, deadline)
            method = "pdf-ocr"
    else:
        raise ValueError(f"unsupported attachment type: {mime}")
    return {
        "text": text[:limit],
        "truncated": truncated or len(text) > limit,
        "pdf_page_limit": (
            MAX_OCR_PDF_PAGES
            if method == "pdf-ocr"
            else MAX_PDF_PAGES
            if mime == "application/pdf"
            else None
        ),
        "extraction_method": method,
        "ocr_pages_processed": ocr_pages,
    }
