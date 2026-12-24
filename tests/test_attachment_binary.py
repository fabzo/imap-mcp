import base64
import hashlib
import json
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient
from test_imap import FakeMailBox, fake_msg

from imap_mcp import attachment_binary, imap, remote

TOKEN = "test_" + "x" * 40
AUTH = {
    "Authorization": f"Bearer {TOKEN}",
    "Accept": "application/json, text/event-stream",
}
PARAMS = {"account": "alpha", "id": "42", "index": 0, "folder": "INBOX"}
PAYLOAD = b"synthetic\x00attachment\xff\xfe\r\n"


def _call(client, params=None, headers=AUTH):
    return client.post(
        "/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "get_attachment", "arguments": params or PARAMS},
        },
    )


@pytest.fixture
def box(monkeypatch, config):
    FakeMailBox.instances = []
    FakeMailBox.failing = set()
    FakeMailBox.messages = [
        fake_msg(
            flags=(),
            size_rfc822=200,
            attachments=[
                SimpleNamespace(
                    filename="../../example.dat",
                    content_type="application/octet-stream",
                    payload=PAYLOAD,
                )
            ],
        ),
    ]
    monkeypatch.setattr(imap, "MailBox", FakeMailBox)
    monkeypatch.setenv("ALPHA_PW", "synthetic-password")
    yield FakeMailBox
    FakeMailBox.messages = []
    FakeMailBox.instances = []


def test_original_attachment_http_resource_and_audit(box, monkeypatch, tmp_path):
    audit_path = tmp_path / "audit.jsonl"
    monkeypatch.setenv("IMAP_MCP_AUDIT_LOG", str(audit_path))
    with TestClient(remote.build_http_app(TOKEN), base_url="http://127.0.0.1:8000") as client:
        assert _call(client, headers={}).status_code == 401
        assert not box.instances
        result = _call(client).json()["result"]
        assert result.get("isError", False) is False
        metadata = result["structuredContent"]
        assert metadata["filename"] == "example.dat"
        assert metadata["resource_uri"].startswith("imap-attachment://sha256/")
        assert metadata["sha256"] == hashlib.sha256(PAYLOAD).hexdigest()
        assert metadata["size"] == len(PAYLOAD)
        content = result["content"]
        assert [c["type"] for c in content] == ["text", "resource"]
        assert content[1]["annotations"]["audience"] == ["user"]
        assert content[1]["resource"]["mimeType"] == "application/octet-stream"
        assert content[1]["resource"]["uri"] == metadata["resource_uri"]
        assert base64.b64decode(content[1]["resource"]["blob"], validate=True) == PAYLOAD
        # Only the binary resource carries its bytes, not text or structured JSON.
        encoded = base64.b64encode(PAYLOAD).decode()
        assert encoded not in content[0]["text"]
        assert encoded not in json.dumps(metadata)
        assert encoded not in audit_path.read_text()
        assert box.instances[0].folder.selected == [("INBOX", True)]
        assert len(box.instances[0].fetches) == 2
        assert all(not x[1]["mark_seen"] for x in box.instances[0].fetches)
        assert box.instances[0].logged_out
        assert box.messages[0].flags == ()
        assert {p.name for p in tmp_path.iterdir()} == {"accounts.toml", "audit.jsonl"}


def test_original_attachment_accepts_active_declared_type_as_opaque_bytes(box):
    payload = b"<script>not executable in server</script>"
    box.messages[0].attachments[0].content_type = "text/html"
    box.messages[0].attachments[0].filename = "report.html"
    box.messages[0].attachments[0].payload = payload
    with TestClient(remote.build_http_app(TOKEN), base_url="http://127.0.0.1:8000") as client:
        result = _call(client).json()["result"]
        assert result["structuredContent"]["content_type"] == "text/html"
        resource = result["content"][1]["resource"]
        assert resource["mimeType"] == "application/octet-stream"
        assert base64.b64decode(resource["blob"]) == payload


@pytest.mark.parametrize(
    "updates,error",
    [
        ({"account": "off"}, "disabled"),
        ({"id": "42:*"}, "single numeric IMAP UID"),
        ({"folder": "INBOX\r\n"}, "control"),
        ({"index": -1}, "out of range"),
    ],
)
def test_bad_original_attachment_inputs_fail_before_login(box, updates, error):
    with TestClient(remote.build_http_app(TOKEN), base_url="http://127.0.0.1:8000") as client:
        result = _call(client, PARAMS | updates).json()["result"]
        assert result["isError"]
        assert error in result["content"][0]["text"]
        assert not box.instances


@pytest.mark.parametrize("size", [0, 25 * 1024 * 1024 + 1])
def test_oversized_or_unknown_message_rejected_before_full_fetch(box, size):
    box.messages[0].size_rfc822 = size
    with TestClient(remote.build_http_app(TOKEN), base_url="http://127.0.0.1:8000") as client:
        result = _call(client).json()["result"]
        assert result["isError"]
        assert "message size" in result["content"][0]["text"]
        assert len(box.instances[0].fetches) == 1
        assert box.instances[0].fetches[0][1]["headers_only"]
        assert box.instances[0].logged_out


def test_oversized_original_attachment_refused(box, monkeypatch):
    monkeypatch.setattr(attachment_binary, "MAX_BYTES", 8)
    with TestClient(remote.build_http_app(TOKEN), base_url="http://127.0.0.1:8000") as client:
        result = _call(client).json()["result"]
        assert result["isError"]
        assert "8-byte" in result["content"][0]["text"]
        assert all(c["type"] == "text" for c in result["content"])


def test_absent_original_attachment_or_incorrect_index(box):
    with TestClient(remote.build_http_app(TOKEN), base_url="http://127.0.0.1:8000") as client:
        result = _call(client, PARAMS | {"index": 1}).json()["result"]
        assert result["isError"]
        assert "out of range" in result["content"][0]["text"]
        box.messages = []
        result = _call(client).json()["result"]
        assert result["isError"]
        assert "message not found" in result["content"][0]["text"]
