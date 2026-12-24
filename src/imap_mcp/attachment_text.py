"""Bounded local text extraction for explicitly selected mail attachments."""

from __future__ import annotations

import os
import selectors
import shutil
import subprocess
import tempfile
import time

from .textify import html_to_text

MAX_BYTES = 5 * 1024 * 1024
MAX_CHARS = 24_000
MAX_PDF_PAGES = 30
PDF_TIMEOUT = 10
# Bound bytes read from the parser even for unusually complex PDFs.
MAX_PDF_OUTPUT = MAX_CHARS * 4 + 65_536


def _pdf_text(payload: bytes) -> tuple[str, bool]:
    if not payload.startswith(b"%PDF-"):
        raise ValueError("attachment does not have a PDF signature")
    binary = shutil.which("pdftotext")
    if binary is None:
        raise RuntimeError("PDF text extraction requires pdftotext (Poppler)")
    deadline = time.monotonic() + PDF_TIMEOUT
    output = bytearray()
    truncated = False
    # A private temporary stream is closed immediately; no attachment is retained.
    # A seekable input avoids deadlock between input and output pipes.
    with tempfile.TemporaryFile() as source:
        source.write(payload)
        source.seek(0)
        with subprocess.Popen(
            [binary, "-f", "1", "-l", str(MAX_PDF_PAGES), "-enc", "UTF-8", "-", "-"],
            stdin=source,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            # Do not expose the MCP bearer secret or mailbox credentials to the parser.
            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
        ) as process:
            try:
                assert process.stdout is not None
                with selectors.DefaultSelector() as selector:
                    selector.register(process.stdout, selectors.EVENT_READ)
                    while True:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0 or not selector.select(remaining):
                            raise TimeoutError("PDF extraction timed out")
                        chunk = os.read(process.stdout.fileno(), 8192)
                        if not chunk:
                            break
                        room = MAX_PDF_OUTPUT - len(output)
                        output.extend(chunk[:room])
                        if len(chunk) > room:
                            truncated = True
                            process.kill()
                            break
                if (
                    not truncated
                    and process.wait(timeout=max(0.01, deadline - time.monotonic())) != 0
                ):
                    raise ValueError("PDF extraction failed")
            except (TimeoutError, subprocess.TimeoutExpired) as exc:
                raise ValueError("PDF extraction timed out") from exc
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait()
    return output.decode("utf-8", errors="replace"), truncated


def extract_text(payload: bytes, content_type: str, max_chars: int = MAX_CHARS) -> dict:
    """Never execute, retain, or send an attachment to external services."""
    if len(payload) > MAX_BYTES:
        raise ValueError(f"attachment exceeds the {MAX_BYTES}-byte extraction limit")
    mime = content_type.partition(";")[0].strip().lower()
    truncated = False
    if mime in ("text/plain", "text/csv", "text/calendar", "text/html"):
        text = payload.decode("utf-8-sig", errors="replace")
        if mime == "text/html":
            text = html_to_text(text)
    elif mime == "application/pdf":
        text, truncated = _pdf_text(payload)
    else:
        raise ValueError(f"unsupported attachment type: {mime}")
    limit = min(MAX_CHARS, max(1, max_chars))
    return {
        "text": text[:limit],
        "truncated": truncated or len(text) > limit,
        "pdf_page_limit": MAX_PDF_PAGES if mime == "application/pdf" else None,
    }
