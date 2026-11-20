"""Managed TLS/key and OAuth grants do not depend on browser-provided headers."""
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import pytest

from app.mcp.client import McpClient
from app.mcp.manager import McpManager
from app.mcp.oauth import AuthServerMeta
from app.mcp.token_store import McpTokenStore
from app.auth.credential_store import CredentialStore
from app.mcp.tool_wrapper import McpToolWrapper
from mcp.types import Tool


def test_dynamic_registration_alone_is_not_a_configured_credential(tmp_path):
    store = McpTokenStore(storage_root=tmp_path, credential_store=CredentialStore(
        fallback_path=tmp_path / "fallback.json", native_backend=None))
    store.save_client_id("security-pencheff", "registered-client")
    assert not store.has_token("security-pencheff")


def test_pencheff_schema_cannot_advertise_unimplemented_or_executable_arguments():
    client = McpClient("security-pencheff", {"integration": "pencheff"})
    tool = McpToolWrapper(client, Tool(name="pentest_init", inputSchema={
        "type": "object", "properties": {key: {"type": "string"} for key in
            ("target_url", "credentials", "scope", "repos", "command", "llm_config")},
        "required": ["target_url", "command"],
    }))
    schema = tool.parameters_schema()
    assert set(schema["properties"]) == {"target_url"}
    assert schema["required"] == ["target_url"]
    assert schema["additionalProperties"] is False
    assert tool.requires_approval


@pytest.mark.parametrize("name,properties,required", [
    ("zap_create_context", {"url"}, ["url"]),
    ("zap_generate_report", {"template", "title"}, ["template"]),
])
def test_zap_schema_does_not_ask_model_for_server_managed_paths_or_context_names(name, properties, required):
    client = McpClient("security-zap", {"integration": "zap"})
    tool = McpToolWrapper(client, Tool(name=name, inputSchema={"type": "object", "properties": {
        key: {"type": "string"} for key in ("name", "url", "file_path", "template", "title")},
        "required": ["file_path", "name"]}))
    assert set(tool.parameters_schema()["properties"]) == properties
    assert tool.parameters_schema()["required"] == required


def test_managed_zap_key_is_private_raw_and_redacted(tmp_path, monkeypatch):
    key = tmp_path / "mcp.key"
    key.write_text("private-scanner-key")
    key.chmod(0o600)
    monkeypatch.setenv("SUXIAOYOU_ZAP_MCP_KEY_FILE", str(key))
    client = McpClient("security-zap", {"type": "remote", "integration": "zap", "auth_mode": "raw_authorization"})
    assert client._request_headers() == {"Authorization": "private-scanner-key"}
    assert client.scrub_sensitive_text("x private-scanner-key") == "x [redacted]"


@pytest.mark.parametrize("kind", ["public", "symlink", "fifo"])
def test_managed_key_rejects_unsafe_files(tmp_path, monkeypatch, kind):
    import os
    key = tmp_path / "mcp.key"
    if kind == "fifo":
        os.mkfifo(key, 0o600)
    elif kind == "symlink":
        (tmp_path / "source").write_text("secret")
        key.symlink_to(tmp_path / "source")
    else:
        key.write_text("secret")
        key.chmod(0o644)
    monkeypatch.setenv("SUXIAOYOU_ZAP_MCP_KEY_FILE", str(key))
    client = McpClient("security-zap", {"integration": "zap", "auth_mode": "raw_authorization"})
    with pytest.raises((ValueError, OSError)):
        client._request_headers()


@pytest.mark.asyncio
async def test_manager_allows_deployment_key_bootstrap_without_saved_pat(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SUXIAOYOU_ZAP_MCP_KEY_FILE", str(tmp_path / "mcp.key"))
    manager = McpManager({"security-zap": {"type": "remote", "integration": "zap", "enabled": True,
                                          "auth_mode": "raw_authorization"}})
    manager._token_store = MagicMock(get=MagicMock(return_value=None))
    client = McpClient("security-zap", {"integration": "zap"})

    async def connect():
        client.status = "connected"
    client.connect = AsyncMock(side_effect=connect)
    with patch.object(manager, "_new_client", return_value=client):
        assert await manager.reconnect("security-zap")
    client.connect.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("integration", ["pencheff", ""])
async def test_pencheff_uses_default_mcp_grant_without_clerk_oidc_scopes(tmp_path, monkeypatch, integration):
    monkeypatch.chdir(tmp_path)
    manager = McpManager({"remote": {"type": "remote", "url": "https://mcp.pencheff.com/mcp", "integration": integration}})
    manager._token_store = MagicMock(get_client_id=MagicMock(return_value="registered-client"))
    metadata = AuthServerMeta("https://clerk.pencheff.com/oauth/authorize", "https://clerk.pencheff.com/oauth/token",
                              scopes=["openid", "email"])
    with patch("app.mcp.manager.discover_auth_server", AsyncMock(return_value=metadata)):
        auth = await manager.start_auth("remote", "http://localhost:3350/api/connectors/oauth/callback")
    query = parse_qs(urlsplit(auth["auth_url"]).query)
    assert query.get("scope") == (None if integration == "pencheff" else ["openid email"])
    assert query["code_challenge_method"] == ["S256"]
    assert manager._pending_auths[auth["state"]].pkce_verifier
