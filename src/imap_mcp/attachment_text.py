"""Bounded local text extraction for explicitly selected mail attachments."""

from __future__ import annotations

import shutil
import subprocess

from .textify import html_to_text

MAX_BYTES = 5 * 1024 * 1024
MAX_CHARS = 24_000
MAX_PDF_PAGES = 30
PDF_TIMEOUT = 10


def extract_text(payload: bytes, content_type: str, max_chars: int = MAX_CHARS) -> dict:
    """Never execute, save, or send an attachment to external services."""
    if len(payload) > MAX_BYTES:
        raise ValueError(f"attachment exceeds the {MAX_BYTES}-byte extraction limit")
    mime = content_type.partition(";")[0].strip().lower()
    if mime in ("text/plain", "text/csv", "text/calendar", "text/html"):
        text = payload.decode("utf-8-sig", errors="replace")
        if mime == "text/html":
            text = html_to_text(text)
    elif mime == "application/pdf":
        if not payload.startswith(b"%PDF-"):
            raise ValueError("attachment does not have a PDF signature")
        binary = shutil.which("pdftotext")
        if binary is None:
            raise RuntimeError("PDF text extraction requires pdftotext (Poppler)")
        try:
            result = subprocess.run(
                [binary, "-f", "1", "-l", str(MAX_PDF_PAGES), "-enc", "UTF-8", "-", "-"],
                input=payload,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=PDF_TIMEOUT,
                check=True,
                # Do not expose the MCP bearer secret or mailbox credentials to the parser.
                env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            raise ValueError("PDF extraction failed or timed out") from exc
        text = result.stdout.decode("utf-8", errors="replace")
    else:
        raise ValueError(f"unsupported attachment type: {mime}")
    limit = min(MAX_CHARS, max(1, max_chars))
    return {
        "text": text[:limit],
        "truncated": len(text) > limit,
        "pdf_page_limit": MAX_PDF_PAGES if mime == "application/pdf" else None,
    }
