import pytest
from starlette.testclient import TestClient

from imap_mcp import imap, remote

# Synthetic secret only; never use a real bearer token in tests.
TOKEN = "test_" + "x" * 40
AUTH = {"Authorization": f"Bearer {TOKEN}", "Accept": "application/json, text/event-stream"}


def call(client, method, params=None, headers=None):
    return client.post(
        "/mcp",
        headers=AUTH if headers is None else headers,
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
    )


def test_fail_closed():
    for value in (None, "", "short", "x" * 32 + "\n"):
        with pytest.raises(ValueError):
            remote.validate_token(value)


def test_http_requires_bearer(config):
    with TestClient(remote.build_http_app(TOKEN), base_url="http://127.0.0.1:8000") as client:
        assert call(client, "tools/list", headers={}).status_code == 401
        assert (
            call(client, "tools/list", headers={"Authorization": "Bearer invalid"}).status_code
            == 401
        )
        assert call(client, "tools/list", headers=AUTH).status_code == 200


def test_http_tool_allowlist_and_global_search(config, monkeypatch):
    def fetch(account, **kwargs):
        assert account.key != "off"
        assert kwargs["query"] == "synthetic invoice"
        return [
            {
                "account": account.key,
                "folder": "INBOX",
                "id": "1",
                "subject": "Synthetic invoice",
                "date": "2026-01-01T00:00:00+00:00",
            }
        ]

    monkeypatch.setattr(imap, "fetch_rows", fetch)
    with TestClient(remote.build_http_app(TOKEN), base_url="http://127.0.0.1:8000") as client:
        tools = call(client, "tools/list").json()["result"]["tools"]
        assert {t["name"] for t in tools} == {
            "list_accounts",
            "list_folders",
            "list_emails",
            "search_emails",
            "get_email",
            "read_attachment",
            "get_attachment",
        }
        result = call(
            client,
            "tools/call",
            {
                "name": "search_emails",
                "arguments": {"query": "synthetic invoice"},
            },
        ).json()["result"]
        import json

        text = json.dumps(result)
        assert "alpha" in text and "gmailish" in text and '"off"' not in text
        single = call(
            client,
            "tools/call",
            {
                "name": "search_emails",
                "arguments": {"query": "synthetic invoice", "account": "alpha"},
            },
        ).json()["result"]
        assert "alpha" in json.dumps(single) and "gmailish" not in json.dumps(single)
        denied = call(
            client,
            "tools/call",
            {
                "name": "list_folders",
                "arguments": {"account": "off"},
            },
        ).json()["result"]
        assert denied["isError"]


def test_http_rejects_foreign_host_and_origin(config):
    with TestClient(remote.build_http_app(TOKEN), base_url="http://127.0.0.1:8000") as client:
        assert (
            call(client, "tools/list", headers=AUTH | {"Host": "evil.example.com"}).status_code
            != 200
        )
        assert (
            call(
                client, "tools/list", headers=AUTH | {"Origin": "https://evil.example.com"}
            ).status_code
            != 200
        )
