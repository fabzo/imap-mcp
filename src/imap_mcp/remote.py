"""Authenticated loopback-only Streamable HTTP transport.

Expose it to a remote MCP client through a trusted TLS tunnel/reverse proxy.
The HTTP mode deliberately omits the local filesystem attachment tool.
"""

from __future__ import annotations

import hmac
import os
import re
from importlib.metadata import version

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send

from . import server

TOKEN_ENV = "IMAP_MCP_HTTP_TOKEN"


def validate_token(token: str | None) -> str:
    """Fail closed: require a long URL-safe bearer secret."""
    if token is None or not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", token):
        raise ValueError(f"{TOKEN_ENV} must be a URL-safe secret of 32–256 characters")
    return token


class RequireBearer:
    def __init__(self, app: ASGIApp, token: str):
        self.app = app
        self.expected = ("Bearer " + validate_token(token)).encode("ascii")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            auth = [value for key, value in scope["headers"] if key.lower() == b"authorization"]
            if len(auth) != 1 or not hmac.compare_digest(auth[0], self.expected):
                response = Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


def build_http_app(token: str) -> ASGIApp:
    """Register only explicit read-only tools, with no arbitrary local path access."""
    token = validate_token(token)
    remote = MCPServer("imap-mcp", version=version("imap-mcp"))
    for tool in (
        server.list_accounts,
        server.list_folders,
        server.list_emails,
        server.search_emails,
        server.get_email,
        server.read_attachment,
    ):
        remote.add_tool(tool)
    remote.add_tool(server.get_attachment, annotations=server.attachment_binary.ANNOTATIONS)
    app = remote.streamable_http_app(
        stateless_http=True,
        json_response=True,
        max_request_body_size=64 * 1024,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*"],
            allowed_origins=[],
        ),
    )
    return RequireBearer(app, token)


def run_http(port: int) -> None:
    token = validate_token(os.environ.get(TOKEN_ENV))
    uvicorn.run(
        build_http_app(token),
        host="127.0.0.1",
        port=port,
        proxy_headers=False,
        access_log=False,
    )
