"""Pencheff policy/terminal-state contracts; no network, vendor login or scans."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from mcp.types import CallToolResult, TextContent, Tool
import pytest
import pytest_asyncio

from app.security_scanning import adapter
from app.security_scanning.jobs import SecurityScanJobService
from app.security_scanning.runtime import set_job_service
from app.session.file_delivery import explicit_delivery_paths

TARGET = "https://8.8.8.8/app"


class Client:
    name = "security-pencheff"

    def __init__(self):
        self.config = {"integration": "pencheff", "allowed_targets": [TARGET]}
        self.calls = []
        self.response = {"new_findings": 0, "total_findings": 0}
        self.is_error = False

    def scrub_sensitive_text(self, value):
        return value.replace("SECRET", "[REDACTED]")

    def tool_id(self, name):
        return self.name + "_" + name

    async def call_tool(self, name, args):
        self.calls.append((name, args))
        text = self.response if isinstance(self.response, str) else json.dumps(self.response)
        return CallToolResult(content=[TextContent(type="text", text=text)], isError=self.is_error)


@pytest_asyncio.fixture
async def integration(tmp_path, monkeypatch):
    monkeypatch.delenv("SUXIAOYOU_SECURITY_TARGET_CIDRS", raising=False)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    service = SecurityScanJobService(tmp_path / "state" / "jobs.db")
    set_job_service(service)
    client = Client()
    context = SimpleNamespace(session_id="chat-one", workspace=str(workspace))
    service.bind_remote_session(connector_id=client.name, external_id="remote-owned",
                                session_id=context.session_id, scope_snapshot=[TARGET])
    yield service, client, context
    await service.shutdown()
    set_job_service(None)


async def execute(client, ctx, name, args):
    # Deliberately let a remote schema advertise every supplied argument. The
    # server-owned contract still needs to reject dangerous new extensions.
    tool = Tool(name=name, inputSchema={"type": "object", "properties": {key: {} for key in args}})
    return await adapter.execute_security_tool(client, tool, args, ctx)


async def finish(service, client):
    await asyncio.gather(*list(service._tasks.values()))
    return service.list_jobs(client.name)[0]


@pytest.mark.parametrize("name,extra", [
    ("scan_websocket", {"websocket_urls": ["wss://1.1.1.1/app/socket"]}),
    ("scan_websocket", {"websocket_urls": ["ws://8.8.8.8/app/socket"]}),
    ("scan_websocket", {"websocket_urls": ["wss://8.8.8.8:8443/app/socket"]}),
    ("scan_websocket", {"websocket_urls": ["wss://8.8.8.8/another/socket"]}),
    ("scan_oauth", {"oauth_endpoint": "https://1.1.1.1/oauth"}),
    ("scan_injection", {"endpoints": ["https://1.1.1.1/app"]}),
])
async def test_out_of_scope_websocket_oauth_and_endpoint_never_reach_vendor(integration, name, extra):
    service, client, ctx = integration
    result = await execute(client, ctx, name, {"session_id": "remote-owned", **extra})
    assert result.error == "security_target_not_allowed"
    assert client.calls == [] and service.list_jobs(client.name) == []


@pytest.mark.parametrize("name,extra", [
    ("scan_websocket", {"websocket_urls": ["wss://8.8.8.8/app/socket"]}),
    ("scan_oauth", {"oauth_endpoint": "https://8.8.8.8/app/oauth"}),
    ("scan_injection", {"endpoints": ["https://8.8.8.8/app/api"]}),
])
async def test_owned_web_subset_preserves_original_authorized_uris(integration, name, extra):
    service, client, ctx = integration
    args = {"session_id": "remote-owned", **extra}
    assert not (await execute(client, ctx, name, args)).error
    assert (await finish(service, client)).status == "succeeded"
    assert client.calls == [(name, args)]


@pytest.mark.parametrize("name,args", [
    ("scan_auth", {"session_id": "remote-owned", "new_vendor_url": "https://1.1.1.1"}),
    ("scan_auth", {"session_id": "remote-owned", "types": [{"command": "blocked"}]}),
    ("scan_injection", {"session_id": "remote-owned", "endpoints": [{"url": TARGET}]}),
    ("pentest_configure", {"session_id": "remote-owned", "updates": {"depth": "deep", "oauth_endpoint": "https://1.1.1.1"}}),
    ("pentest_configure", {"session_id": "remote-owned", "updates": {"attached_repos": ["https://1.1.1.1/repo"]}}),
    ("pentest_configure", {"session_id": "remote-owned", "updates": {"depth": ["deep"]}}),
    ("pentest_init", {"target_url": TARGET, "credentials": {"token": "SECRET"}}),
    ("check_dependencies", {"install_missing": True}),
    ("scan_vendor_future", {"session_id": "remote-owned"}),
])
async def test_remote_schema_and_nested_objects_cannot_expand_fixed_contract(integration, name, args):
    service, client, ctx = integration
    result = await execute(client, ctx, name, args)
    assert result.error == "security_argument_not_supported"
    assert client.calls == [] and service.list_jobs(client.name) == []


@pytest.mark.parametrize("name", sorted(adapter._PEN_BLOCKED))
async def test_unimplemented_host_port_repository_and_remote_path_contracts_are_blocked(integration, name):
    service, client, ctx = integration
    result = await execute(client, ctx, name, {"session_id": "remote-owned"})
    assert result.error == "security_argument_not_supported"
    assert client.calls == [] and service.list_jobs(client.name) == []


async def test_session_ownership_and_fresh_dns_policy_apply_before_reuse(integration):
    service, client, ctx = integration
    peer = SimpleNamespace(session_id="another-chat", workspace=ctx.workspace)
    assert (await execute(client, peer, "scan_auth", {"session_id": "remote-owned"})).error == "security_session_not_owned"
    private = "https://127.0.0.1/app"
    client.config["allowed_targets"] = [private]
    service.bind_remote_session(connector_id=client.name, external_id="remote-private",
                                session_id=ctx.session_id, scope_snapshot=[private])
    assert (await execute(client, ctx, "scan_auth", {"session_id": "remote-private"})).error == "security_target_not_allowed"
    assert client.calls == []


@pytest.mark.parametrize("response", [
    {"error": "SECRET remote failure"}, {"errors": ["SECRET diagnostic"]},
    {"status": "failed"}, {"status": "partial"}, {"status": "cancelled"},
    {"success": False}, {"ok": "false"}, {"status": "running"},
    {"status": "queued"}, {"status": "IN PROGRESS"}, {"status": "vendor_unknown"},
    {"message": "SECRET no completion contract"}, "SECRET not authorized",
])
async def test_failed_pending_or_unknown_vendor_results_never_succeed_or_replay(integration, response):
    service, client, ctx = integration
    client.response = response
    assert not (await execute(client, ctx, "scan_auth", {"session_id": "remote-owned"})).error
    job = await finish(service, client)
    assert job.status == "unknown" and not job.remote_stop_confirmed and not job.admission_released
    assert "SECRET" not in json.dumps(job.result_snapshot)
    assert "diagnostic" not in json.dumps(job.result_snapshot)
    again = await execute(client, ctx, "scan_auth", {"session_id": "remote-owned"})
    assert again.error == "unknown_jobs_require_acknowledgement"
    assert len(client.calls) == 1


async def test_protocol_error_also_stays_unknown_without_error_text(integration):
    service, client, ctx = integration
    client.response, client.is_error = {"message": "SECRET provider response"}, True
    await execute(client, ctx, "scan_auth", {"session_id": "remote-owned"})
    job = await finish(service, client)
    assert job.status == "unknown"
    assert job.error_code == "security_remote_tool_failed"
    assert job.result_snapshot is None


async def test_successful_initialization_creates_only_owned_scope_binding(integration):
    service, client, ctx = integration
    client.response = {"session_id": "remote-new", "target": TARGET}
    await execute(client, ctx, "pentest_init", {"target_url": TARGET})
    assert (await finish(service, client)).status == "succeeded"
    assert client.calls == [("pentest_init", {"target_url": TARGET, "scope": [TARGET]})]
    assert service.get_remote_session(connector_id=client.name, external_id="remote-new")["scope_snapshot"] == [TARGET]


async def test_inline_report_becomes_real_file_and_compatible_deliverable(integration, monkeypatch):
    service, client, ctx = integration
    client.response = {"content": "# Report\n完成", "format": "markdown"}
    delivered = []
    async def deliver(context, artifact, tool_id):
        assert context is ctx and tool_id == "security-pencheff_generate_report"
        delivered.append(artifact)
    monkeypatch.setattr(adapter, "_deliver", deliver)
    await execute(client, ctx, "generate_report", {"session_id": "remote-owned", "format": "markdown"})
    job = await finish(service, client)
    assert job.status == "succeeded" and job.artifacts == delivered
    from pathlib import Path
    assert Path(job.artifacts[0]["path"]).read_text() == "# Report\n完成"
    status = await execute(client, ctx, "security_job_status", {"job_id": job.id})
    assert explicit_delivery_paths("security-pencheff_security_job_status", status.metadata) == [job.artifacts[0]["path"]]


async def test_global_dependency_check_is_read_only(integration):
    service, client, ctx = integration
    client.response = {"dependencies": []}
    result = await execute(client, ctx, "check_dependencies", {"install_missing": False})
    assert not result.error and not service.list_jobs(client.name)
    assert client.calls == [("check_dependencies", {"install_missing": False})]
