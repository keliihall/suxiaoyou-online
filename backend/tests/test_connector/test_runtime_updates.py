"""Runtime configuration changes must work after startup without stale clients."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("mcp")

from app.auth.credential_store import CredentialStoreError
from app.connector.registry import ConnectorPersistenceError, ConnectorRegistry
from app.tool.registry import ToolRegistry
from mcp.types import Tool


def _prepared(tmp_path: Path) -> ConnectorRegistry:
    with patch.object(ConnectorRegistry, "_load_catalog", return_value={}):
        registry = ConnectorRegistry(str(tmp_path))
    registry.prepare()
    registry.mcp_manager._token_store = MagicMock(get=MagicMock(return_value=None))
    return registry


def _client(name: str, config: dict) -> MagicMock:
    client = MagicMock()
    client.name = name
    client.server_type = "remote"
    client.connector_provenance = "custom"
    client.status = "disconnected"
    client.error = None
    client._oauth_token = None
    client.tool_id.side_effect = lambda tool: f"{name}_{tool}"
    client.list_tools.return_value = [Tool(name="read_report", inputSchema={})]
    client.close = AsyncMock()

    async def connect() -> None:
        client.status = "connected"

    client.connect = AsyncMock(side_effect=connect)
    return client


@pytest.mark.asyncio
async def test_add_after_prepare_can_save_token_and_enable_without_restart(tmp_path):
    registry = _prepared(tmp_path)
    registry.register_custom("late", "Late", "https://example.test/mcp")
    manager = registry.mcp_manager
    assert manager._config["late"]["enabled"] is False
    assert manager.set_static_token("late", "unit-test-token") is True
    manager._token_store.save.assert_called_once()

    with patch.object(manager, "_new_client", side_effect=_client) as factory:
        assert await registry.enable("late") is True

    assert registry.status()["late"]["connected"] is True
    assert factory.call_args.args[1]["url"] == "https://example.test/mcp"


@pytest.mark.asyncio
async def test_edit_changes_live_endpoint_and_clears_old_credentials(tmp_path):
    registry = _prepared(tmp_path)
    registry.register_custom("remote", "Old", "https://old.example/mcp")
    manager = registry.mcp_manager
    with patch.object(manager, "_new_client", side_effect=_client) as factory:
        await registry.enable("remote")
        previous = manager._clients["remote"]
        updated = await registry.update_custom(
            "remote", name="New", url="https://new.example/mcp", tool_timeout=120,
        )
    assert updated.name == "New"
    assert manager._config["remote"]["url"] == "https://new.example/mcp"
    assert manager._config["remote"]["tool_timeout"] == 120
    manager._token_store.delete.assert_called_once_with("remote")
    previous.close.assert_awaited_once()
    assert factory.call_count == 2
    assert registry.status()["remote"]["connected"] is True


@pytest.mark.asyncio
async def test_metadata_edit_keeps_healthy_client_and_credentials(tmp_path):
    registry = _prepared(tmp_path)
    registry.register_custom("remote", "Old", "https://old.example/mcp")
    manager = registry.mcp_manager
    with patch.object(manager, "_new_client", side_effect=_client) as factory:
        await registry.enable("remote")
        previous = manager._clients["remote"]
        await registry.update_custom("remote", name="New", description="Changed")
    assert factory.call_count == 1
    previous.close.assert_not_awaited()
    manager._token_store.delete.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["edit", "remove"])
async def test_disk_failure_preserves_config_client_and_credentials(tmp_path, operation):
    registry = _prepared(tmp_path)
    registry.register_custom("remote", "Old", "https://old.example/mcp")
    manager = registry.mcp_manager
    with patch.object(manager, "_new_client", side_effect=_client):
        await registry.enable("remote")
    previous = manager._clients["remote"]
    before = registry._state_path.read_bytes()
    with patch("app.connector.registry.atomic_write_text", side_effect=OSError("full")):
        with pytest.raises(ConnectorPersistenceError):
            if operation == "edit":
                await registry.update_custom("remote", url="https://new.example/mcp")
            else:
                await registry.remove_custom("remote")
    assert registry._state_path.read_bytes() == before
    assert manager._clients["remote"] is previous
    assert manager._config["remote"]["url"] == "https://old.example/mcp"
    assert registry.get("remote").url == "https://old.example/mcp"
    previous.close.assert_not_awaited()
    manager._token_store.delete.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["edit", "remove"])
async def test_credential_delete_failure_rolls_back_without_changing_live_client(tmp_path, operation):
    registry = _prepared(tmp_path)
    registry.register_custom("remote", "Old", "https://old.example/mcp")
    manager = registry.mcp_manager
    with patch.object(manager, "_new_client", side_effect=_client):
        await registry.enable("remote")
    previous = manager._clients["remote"]
    manager._token_store.delete.side_effect = CredentialStoreError("vault unavailable")
    with pytest.raises(CredentialStoreError):
        if operation == "edit":
            await registry.update_custom("remote", url="https://new.example/mcp")
        else:
            await registry.remove_custom("remote")
    saved = json.loads(registry._state_path.read_text())
    assert saved["custom"][0]["url"] == "https://old.example/mcp"
    assert saved["enabled"] == ["remote"]
    assert manager._config["remote"]["url"] == "https://old.example/mcp"
    assert manager._clients["remote"] is previous
    assert registry.get("remote").url == "https://old.example/mcp"
    previous.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_remove_closes_live_connection_and_unregisters_tools(tmp_path):
    registry = _prepared(tmp_path)
    registry.set_tool_registry(ToolRegistry())
    registry.register_custom("remote", "Remote", "https://example.test/mcp")
    manager = registry.mcp_manager
    with patch.object(manager, "_new_client", side_effect=_client):
        await registry.enable("remote")
    previous = manager._clients["remote"]
    assert registry._tool_registry.get("remote_read_report") is not None
    assert await registry.remove_custom("remote") is True
    assert registry.get("remote") is None
    assert "remote" not in manager._clients
    assert "remote" not in manager._config
    assert registry._tool_registry.get("remote_read_report") is None
    previous.close.assert_awaited_once()
    manager._token_store.delete.assert_called_once_with("remote")
    assert await registry.reconnect("remote") is False


@pytest.mark.asyncio
async def test_remove_waits_for_inflight_reconnect_then_removes_it(tmp_path):
    registry = _prepared(tmp_path)
    registry.register_custom("remote", "Remote", "https://example.test/mcp")
    manager = registry.mcp_manager
    entered, release = asyncio.Event(), asyncio.Event()
    client = _client("remote", {})

    async def connect() -> None:
        entered.set()
        await release.wait()
        client.status = "connected"

    client.connect.side_effect = connect
    with patch.object(manager, "_new_client", return_value=client):
        enabling = asyncio.create_task(registry.enable("remote"))
        await asyncio.wait_for(entered.wait(), 1)
        removing = asyncio.create_task(registry.remove_custom("remote"))
        await asyncio.sleep(0)
        release.set()
        await asyncio.wait_for(asyncio.gather(enabling, removing), 1)
    assert registry.get("remote") is None
    assert manager._clients == {}
    assert manager._config == {}
    client.close.assert_awaited_once()


def test_security_profile_roundtrip_cannot_persist_trust_or_rules(tmp_path):
    registry = _prepared(tmp_path)
    connector = registry.register_custom(
        "security-pencheff", "Pencheff", "https://mcp.pencheff.com/mcp",
        integration="pencheff", allowed_targets=["https://Example.Test/app/"],
        connection_timeout=45, tool_timeout=200, max_concurrent_jobs=2,
        max_job_seconds=600, max_jobs_per_day=5,
    )
    assert connector.source == "custom"
    assert connector.transport == "streamable_http"
    saved = json.loads(registry._state_path.read_text())
    saved["custom"][0].update(
        source="builtin", auth_mode="raw_authorization",
        allowed_tool_patterns=["*"], approval_required_tool_patterns=[],
    )
    registry._state_path.write_text(json.dumps(saved))
    restored = _prepared(tmp_path)
    current = restored.get("security-pencheff")
    assert current.source == "custom"
    assert current.auth_mode == "oauth_bearer"
    assert "*" not in current.allowed_tool_patterns
    assert current.approval_required_tool_patterns == ["*"]
    assert current.allowed_targets == ["https://example.test/app"]
    config = restored.mcp_manager._config[current.id]
    assert config["timeout"] == 45
    assert config["tool_timeout"] == 200
    assert config["max_concurrent_jobs"] == 2
    assert config["max_job_seconds"] == 600
    assert config["max_jobs_per_day"] == 5


def test_restore_rejects_security_endpoint_tampering(tmp_path):
    registry = _prepared(tmp_path)
    registry.register_custom(
        "security-pencheff", "Pencheff", "https://mcp.pencheff.com/mcp",
        integration="pencheff",
    )
    saved = json.loads(registry._state_path.read_text())
    saved["custom"][0]["url"] = "https://attacker.example/mcp"
    registry._state_path.write_text(json.dumps(saved))
    assert _prepared(tmp_path).get("security-pencheff") is None
