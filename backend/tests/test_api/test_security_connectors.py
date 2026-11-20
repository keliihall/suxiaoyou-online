"""HTTP boundary tests using real private registries/jobs, without remote services."""
from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

from app.auth.credential_store import CredentialStore
from app.connector.registry import ConnectorRegistry
from app.security_scanning.jobs import SecurityScanJobService


pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def isolated_private_state(monkeypatch, tmp_path):
    """Never consult the operator's project, credentials, endpoints or OS vault."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SUXIAOYOU_PRIVATE_DATA_DIR", str(tmp_path / "private"))
    monkeypatch.setenv("SUXIAOYOU_ZAP_MCP_URL", "https://127.0.0.1:8282")
    monkeypatch.delenv("SUXIAOYOU_ZAP_MCP_ALLOWED_URLS", raising=False)
    store = CredentialStore(fallback_path=tmp_path / "private/fallback.json", native_backend=None)
    monkeypatch.setattr("app.auth.credential_store.get_credential_store", lambda: store)
    monkeypatch.setattr("app.mcp.token_store.get_credential_store", lambda: store)


@pytest.fixture
def registry(app_client, tmp_path):
    value = ConnectorRegistry(project_dir=str(tmp_path / "workspace"))
    value.prepare()
    # Disabled configuration updates should never reach a remote connection.
    value.mcp_manager._connect_locked = AsyncMock(side_effect=AssertionError("No remote connection in API tests"))
    app_client.app.state.connector_registry = value
    return value


@pytest.fixture
def jobs(app_client, tmp_path):
    service = SecurityScanJobService(tmp_path / "jobs/jobs.sqlite3")
    app_client.app.state.security_scan_jobs = service
    return service


async def add(app_client, integration="zap", **values):
    response = await app_client.post(f"/api/connectors/presets/{integration}", json=values)
    assert response.status_code == 200
    assert response.json()["success"] is True
    return response.json()["connector"]


def create_job(service, connector_id="security-zap"):
    return service.create_job(
        connector_id=connector_id, session_id="chat-private", tool_name="zap_start_spider",
        args_snapshot={"private_test_input": "test-sensitive-argument-marker"},
        scope_snapshot=["https://approved.example/private-scope"],
        workspace="/private/test-workspace-marker",
    )


def assert_private_job_fields_absent(value):
    encoded = json.dumps(value)
    for private in ("args_snapshot", "scope_snapshot", "result_snapshot", "workspace",
                    "test-sensitive-argument-marker", "private-scope", "test-workspace-marker",
                    "test-sensitive-result-marker"):
        assert private not in encoded


async def test_security_preset_static_route_returns_server_owned_profiles(app_client, registry):
    response = await app_client.get("/api/connectors/presets/security")
    assert response.status_code == 200
    profiles = {p["id"]: p for p in response.json()["presets"]}
    assert set(profiles) == {"security-zap", "security-pencheff"}
    assert profiles["security-zap"]["auth_mode"] == "raw_authorization"
    assert profiles["security-zap"]["url"] == "https://127.0.0.1:8282"
    assert profiles["security-pencheff"]["auth_mode"] == "oauth_bearer"
    assert profiles["security-pencheff"]["url"] == "https://mcp.pencheff.com/mcp"
    assert registry.list_connectors() == []


@pytest.mark.parametrize("integration,mode", [("zap", "raw_authorization"), ("pencheff", "oauth_bearer")])
async def test_create_preserves_custom_trust_and_disables_connection_by_default(app_client, registry, integration, mode):
    connector = await add(app_client, integration)
    assert connector["id"] == f"security-{integration}"
    assert connector["source"] == "custom"
    assert connector["enabled"] is False
    assert connector["auth_mode"] == mode
    assert connector["transport"] == "streamable_http"
    saved = registry.get(connector["id"])
    assert saved.allowed_tool_patterns
    assert saved.approval_required_tool_patterns == ["*"]
    manager = registry.mcp_manager
    assert manager._config[connector["id"]]["auth_mode"] == mode
    assert manager._config[connector["id"]]["enabled"] is False
    manager._connect_locked.assert_not_awaited()
    state = json.loads(registry._state_path.read_text())
    assert state["enabled"] == []
    assert state["custom"][0]["integration"] == integration
    assert "auth_mode" not in state["custom"][0]


async def test_create_requires_authenticated_local_session(app_client, registry):
    response = await app_client.post("/api/connectors/presets/zap", json={}, headers={"Authorization": ""})
    assert response.status_code in {401, 403}
    assert registry.list_connectors() == []


@pytest.mark.parametrize("field,value", [
    ("auth_mode", "oauth_bearer"), ("source", "builtin"), ("enabled", True),
    ("headers", {"Authorization": "test-credential-marker"}),
    ("token", "test-credential-marker"), ("api_key", "test-credential-marker"),
    ("transport", "stdio"), ("allowed_tool_patterns", ["*"]),
])
async def test_browser_cannot_supply_trust_auth_or_secret_fields(app_client, registry, field, value):
    response = await app_client.post("/api/connectors/presets/zap", json={field: value})
    assert response.status_code == 422
    assert registry.list_connectors() == []
    assert not registry._state_path.exists()


@pytest.mark.parametrize("integration,url", [
    ("zap", "http://127.0.0.1:8282"), ("zap", "https://attacker.example/mcp"),
    ("zap", "https://127.0.0.1:8282/arbitrary"), ("zap", "https://user:test-credential-marker@127.0.0.1:8282"),
    ("pencheff", "https://attacker.example/mcp"), ("pencheff", "https://mcp.pencheff.com/other"),
    ("pencheff", "https://mcp.pencheff.com/mcp?token=test-credential-marker"),
])
async def test_preset_endpoint_is_operator_owned_and_never_persisted_when_invalid(app_client, registry, integration, url):
    response = await app_client.post(f"/api/connectors/presets/{integration}", json={"url": url})
    assert response.status_code == 200
    assert response.json()["success"] is False
    assert response.json()["error_code"] == "connector_endpoint_not_allowed"
    assert registry.list_connectors() == []
    assert not registry._state_path.exists()


@pytest.mark.parametrize("target", [
    "file:///etc/passwd", "https://user:test-credential-marker@approved.example/app",
    "https://approved.example/app?token=test-credential-marker", "https://approved.example/app#fragment",
    "https://approved.example/a/../admin", "https://approved.example/%2e%2e/admin",
    "https://approved.example/app\nsecond-line",
])
async def test_invalid_scope_and_embedded_credentials_cannot_enter_configuration(app_client, registry, target):
    response = await app_client.post("/api/connectors/presets/zap", json={"allowed_targets": [target]})
    assert response.status_code == 200
    assert response.json()["success"] is False
    assert response.json()["error_code"] == "connector_targets_invalid"
    assert registry.list_connectors() == []
    assert not registry._state_path.exists()


@pytest.mark.parametrize("field", ["name", "url", "connection_timeout", "tool_timeout", "allowed_targets", "max_job_seconds"])
async def test_explicit_null_is_rejected_on_create_and_patch(app_client, registry, field):
    created = await app_client.post("/api/connectors/presets/zap", json={field: None})
    assert created.status_code == 200
    assert created.json()["error_code"] == "connector_invalid"
    assert registry.list_connectors() == []
    await add(app_client)
    before = registry._state_path.read_bytes()
    updated = await app_client.patch("/api/connectors/security-zap", json={field: None})
    assert updated.status_code == 200
    assert updated.json()["error_code"] == "connector_invalid"
    assert registry._state_path.read_bytes() == before


async def test_patch_persists_normalized_scope_and_refreshes_real_manager_configuration(app_client, registry):
    await add(app_client)
    response = await app_client.patch("/api/connectors/security-zap", json={
        "name": "Team ZAP", "description": "Private scanner", "connection_timeout": 45,
        "tool_timeout": 90, "allowed_targets": ["https://APPROVED.example:443/app/", "https://approved.example/app"],
        "max_concurrent_jobs": 2, "max_job_seconds": 600, "max_jobs_per_day": 7,
    })
    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert body["connector"]["name"] == "Team ZAP"
    assert body["connector"]["allowed_targets"] == ["https://approved.example/app"]
    config = registry.mcp_manager._config["security-zap"]
    assert config["timeout"] == 45
    assert config["tool_timeout"] == 90
    assert config["allowed_targets"] == ["https://approved.example/app"]
    assert (config["max_concurrent_jobs"], config["max_job_seconds"], config["max_jobs_per_day"]) == (2, 600, 7)
    assert config["connector_provenance"] == "custom"
    assert config["auth_mode"] == "raw_authorization"
    saved = json.loads(registry._state_path.read_text())["custom"][0]
    for key in ("tool_timeout", "connection_timeout", "allowed_targets", "max_job_seconds", "name"):
        assert saved[key] == body["connector"][key]
    registry.mcp_manager._connect_locked.assert_not_awaited()


@pytest.mark.parametrize("changed", [
    {"allowed_targets": ["https://user:test-credential-marker@approved.example"]},
    {"url": "https://attacker.example/mcp"}, {"token": "test-credential-marker"},
    {"auth_mode": "oauth_bearer"}, {"tool_timeout": 301},
])
async def test_rejected_patch_preserves_durable_and_live_configuration(app_client, registry, changed):
    await add(app_client)
    before_state = registry._state_path.read_bytes()
    before_config = dict(registry.mcp_manager._config["security-zap"])
    response = await app_client.patch("/api/connectors/security-zap", json=changed)
    assert response.status_code == 422 or response.json()["success"] is False
    assert registry._state_path.read_bytes() == before_state
    assert registry.mcp_manager._config["security-zap"] == before_config
    assert "test-credential-marker" not in registry._state_path.read_text()


async def test_disabled_connection_test_does_not_connect_and_enabled_test_uses_registry(app_client, registry):
    await add(app_client)
    reconnect = AsyncMock(return_value=True)
    registry.reconnect = reconnect
    disabled = await app_client.post("/api/connectors/security-zap/test")
    assert disabled.json()["error_code"] == "connector_enable_required"
    reconnect.assert_not_awaited()
    registry.get("security-zap").enabled = True
    enabled = await app_client.post("/api/connectors/security-zap/test")
    assert enabled.json()["success"] is True
    reconnect.assert_awaited_once_with("security-zap")


async def test_jobs_static_route_lists_only_current_connector_and_hides_snapshots(app_client, registry, jobs):
    await add(app_client)
    await add(app_client, "pencheff")
    own = create_job(jobs)
    jobs.mark_unknown(own.id, connector_id=own.connector_id)
    jobs.complete(own.id, connector_id=own.connector_id, result_snapshot={"private": "test-sensitive-result-marker"})
    other = create_job(jobs, "security-pencheff")
    response = await app_client.get("/api/connectors/security-jobs", params={"connector_id": "security-zap"})
    assert response.status_code == 200
    assert [j["id"] for j in response.json()["jobs"]] == [own.id]
    assert other.id not in response.text
    assert_private_job_fields_absent(response.json())
    unknown = await app_client.get("/api/connectors/security-jobs", params={"connector_id": "unregistered"})
    assert unknown.json() == {"jobs": []}


async def test_cancel_is_bound_to_registered_security_connector(app_client, registry, jobs):
    await add(app_client)
    own = create_job(jobs)
    foreign = create_job(jobs, "security-pencheff")
    denied = await app_client.post(f"/api/connectors/security-jobs/{foreign.id}/cancel")
    assert denied.json()["error_code"] == "security_job_not_found"
    assert jobs.get(foreign.id, connector_id=foreign.connector_id).status == "queued"
    cancelled = await app_client.post(f"/api/connectors/security-jobs/{own.id}/cancel")
    assert cancelled.json()["success"] is True
    assert cancelled.json()["job"]["status"] == "cancelled"
    assert cancelled.json()["job"]["remote_stop_confirmed"] is False
    assert_private_job_fields_absent(cancelled.json())


async def test_acknowledgement_requires_explicit_confirmation_and_current_connector(app_client, registry, jobs):
    await add(app_client)
    own = create_job(jobs)
    jobs.mark_unknown(own.id, connector_id=own.connector_id)
    foreign = create_job(jobs, "security-pencheff")
    jobs.mark_unknown(foreign.id, connector_id=foreign.connector_id)
    path = f"/api/connectors/security-jobs/{own.id}/acknowledge"
    denied = await app_client.post(path, json={})
    assert denied.json()["error_code"] == "security_acknowledgement_required"
    assert jobs.get(own.id, connector_id=own.connector_id).admission_released is False
    foreign_response = await app_client.post(f"/api/connectors/security-jobs/{foreign.id}/acknowledge",
                                            json={"acknowledge_remote_may_run": True})
    assert foreign_response.json()["error_code"] == "security_job_not_found"
    assert jobs.get(foreign.id, connector_id=foreign.connector_id).admission_released is False
    accepted = await app_client.post(path, json={"acknowledge_remote_may_run": True})
    assert accepted.json()["success"] is True
    assert accepted.json()["job"]["status"] == "unknown"
    assert accepted.json()["job"]["requires_acknowledgement"] is False
    assert accepted.json()["job"]["remote_stop_confirmed"] is False
    assert_private_job_fields_absent(accepted.json())
