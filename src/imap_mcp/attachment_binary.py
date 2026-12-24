"""Return original attachment bytes as an embedded, non-executable MCP resource.

The resource URI is a content identifier, not a local path or download URL.
Clients that support binary resources can save the decoded blob under the
sanitized filename without needing network access or server-side disk writes.
"""

from __future__ import annotations

import base64
import hashlib
import json
from urllib.parse import quote

from mcp import types

from .imap import safe_filename

# A bounded result keeps memory and JSON transport overhead modest. The shared
# IMAP helper also refuses messages greater than 25 MiB on the wire, or of
# unknown size, before fetching the message body.
MAX_BYTES = 5 * 1024 * 1024
ANNOTATIONS = types.ToolAnnotations(
    readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False
)


def make_result(metadata: dict, payload: bytes) -> types.CallToolResult:
    """Keep the original decoded bytes intact in a binary MCP resource block."""
    if len(payload) > MAX_BYTES:
        raise ValueError(f"attachment exceeds the {MAX_BYTES}-byte retrieval limit")
    filename = safe_filename(metadata.get("filename"))
    digest = hashlib.sha256(payload).hexdigest()
    # The URI deliberately cannot be dereferenced, does not include account or
    # folder data, and never tells a client to access its own local filesystem.
    uri = f"imap-attachment://sha256/{digest}/{quote(filename, safe='')}"
    info = {
        "filename": filename,
        "content_type": metadata["content_type"],
        "size": len(payload),
        "sha256": digest,
        "resource_uri": uri,
        "delivery": "embedded_binary_resource",
    }
    return types.CallToolResult(
        content=[
            types.TextContent(type="text", text=json.dumps(info, ensure_ascii=False)),
            types.EmbeddedResource(
                type="resource",
                resource=types.BlobResourceContents(
                    uri=uri,
                    # Even when a sender claims text/html or another active
                    # type, the original is opaque bytes, not a page to execute.
                    mimeType="application/octet-stream",
                    blob=base64.b64encode(payload).decode("ascii"),
                ),
                annotations=types.Annotations(audience=["user"]),
            ),
        ],
        structuredContent=info,
    )
