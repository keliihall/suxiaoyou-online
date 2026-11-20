"""Scoped ZAP policy tests: mocked MCP boundary, real durable SQLite jobs/files."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from app.security_scanning import adapter
from app.security_scanning.jobs import SecurityScanJobService


def response(text):
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], isError=False, structuredContent=None)


@pytest.fixture
def service(tmp_path):
    return SecurityScanJobService(tmp_path / "private/jobs.sqlite3")


@pytest.fixture
def client():
    return SimpleNamespace(name="security-zap", config={"integration": "zap",
        "allowed_targets": ["https://approved.example/app"], "tool_timeout": 30},
        call_tool=AsyncMock(return_value=response("OK")), scrub_sensitive_text=lambda value: value,
        tool_id=lambda name: "security-zap__" + name)


@pytest.fixture
def ctx(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return SimpleNamespace(session_id="chat-current", workspace=str(workspace), _app_state={})


@pytest.fixture(autouse=True)
def operator_policy(monkeypatch):
    monkeypatch.delenv("SUXIAOYOU_SECURITY_TARGET_CIDRS", raising=False)
    monkeypatch.delenv("SUXIAOYOU_ZAP_BROWSER_ENABLED", raising=False)


@pytest_asyncio.fixture
async def public_dns(monkeypatch):
    resolver = AsyncMock(return_value=[(2, 1, 6, "", ("8.8.8.8", 443))])
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolver)
    return resolver


@pytest.mark.asyncio
@pytest.mark.parametrize("name,args", [("zap_generate_report", {"template": "traditional-html", "file_path": "/tmp/user.html"}),
                                       ("zap_read_resource", {"uri": "zap://alerts"})])
async def test_report_and_alert_reads_reject_empty_scope_before_mcp(service, client, ctx, name, args):
    client.config["allowed_targets"] = []
    with pytest.raises(adapter.ScanPolicyError, match="security_scope_required"):
        await adapter._zap_tool(service, client, name, args, ctx)
    client.call_tool.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("name,args", [("zap_get_history", {"id": "1"}),
    ("zap_read_resource", {"uri": "zap://history/1"}), ("zap_read_resource", {"uri": "zap://contexts"}),
    ("zap_read_resource", {"uri": "zap://sites"})])
async def test_unscoped_history_contexts_and_sites_never_reach_mcp(service, client, ctx, name, args):
    with pytest.raises(adapter.ScanPolicyError, match="security_scoped_history_unavailable"):
        await adapter._zap_tool(service, client, name, args, ctx)
    client.call_tool.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_context_uses_server_name_and_negative_exact_boundary(service, client, ctx, public_dns):
    result = await adapter._zap_tool(service, client, "zap_create_context", {"name": "user-name", "url": "https://approved.example/app"}, ctx)
    call = client.call_tool.await_args
    assert call.args[0] == "zap_create_context"
    config = call.args[1]
    assert re.fullmatch(r"sxy-[0-9a-f]{32}", config["name"])
    assert config["name"] != "user-name"
    assert config["include_regexes"] == []
    exclude = re.compile(config["exclude_regexes"][0])
    for allowed in ("https://approved.example/app", "https://approved.example/app/child", "https://approved.example/app?x=1"):
        assert exclude.match(allowed) is None
    for denied in ("https://approvedXexample/app", "https://approved.example/application", "https://approved.example:8443/app", "https://other.example/app"):
        assert exclude.match(denied)
    binding = service.get_remote_session(connector_id=client.name, external_id="context:" + config["name"])
    assert binding["session_id"] == ctx.session_id
    assert binding["scope_snapshot"] == ["https://approved.example/app"]
    assert json.loads(result.output)["context"] == config["name"]


@pytest.mark.asyncio
async def test_user_supplied_regex_cannot_expand_context(service, client, ctx):
    with pytest.raises(adapter.ScanPolicyError, match="security_scope_regex_not_supported"):
        await adapter._zap_tool(service, client, "zap_create_context", {"url": "https://approved.example/app", "include_regexes": [".*"]}, ctx)
    client.call_tool.assert_not_awaited()


@pytest.mark.asyncio
async def test_out_of_scope_target_is_rejected_before_dns_or_mcp(service, client, ctx, public_dns):
    with pytest.raises(adapter.ScanPolicyError, match="security_target_not_allowed"):
        await adapter._zap_tool(service, client, "zap_start_spider", {"target": "https://approved.example/application"}, ctx)
    public_dns.assert_not_awaited()
    client.call_tool.assert_not_awaited()
    assert service.list_jobs(client.name) == []


@pytest.mark.asyncio
async def test_private_and_mixed_dns_fail_closed_without_operator_cidr(monkeypatch):
    resolver = AsyncMock(return_value=[(2, 1, 6, "", ("10.1.2.3", 443))])
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolver)
    target = "https://approved.example/app"
    with pytest.raises(adapter.ScanPolicyError, match="security_target_not_allowed"):
        await adapter.approved_target(target, [target])
    resolver.return_value.append((2, 1, 6, "", ("8.8.8.8", 443)))
    with pytest.raises(adapter.ScanPolicyError, match="security_target_not_allowed"):
        await adapter.approved_target(target, [target])
    monkeypatch.setenv("SUXIAOYOU_SECURITY_TARGET_CIDRS", "10.1.2.0/24")
    assert await adapter.approved_target(target, [target]) == target


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["zap_start_ajax_spider", "zap_get_ajax_spider_status", "zap_stop_ajax_spider"])
async def test_ajax_requires_explicit_browser_capability(service, client, ctx, name):
    with pytest.raises(adapter.ScanPolicyError, match="security_browser_unavailable"):
        await adapter._zap_tool(service, client, name, {"target": "https://approved.example/app", "scan_id": "ajaxspider-1"}, ctx)
    client.call_tool.assert_not_awaited()


def job(service, client, ctx, *, connector=None, session=None):
    current = service.create_job(connector_id=connector or client.name, session_id=session or ctx.session_id,
        tool_name="zap_start_spider", args_snapshot={"target": "https://approved.example/app"},
        scope_snapshot=["https://approved.example/app"], workspace=ctx.workspace)
    service.set_external_id(current.id, connector_id=current.connector_id, external_id="spider-7")
    return current


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", ["other-connector", "other-chat", "missing"])
async def test_native_scan_id_cannot_stop_another_connector_or_chat(service, client, ctx, owner):
    if owner != "missing":
        job(service, client, ctx, connector="security-other" if owner == "other-connector" else None,
            session="chat-other" if owner == "other-chat" else None)
    with pytest.raises(adapter.ScanPolicyError, match="security_job_not_found"):
        await adapter._zap_tool(service, client, "zap_stop_spider", {"scan_id": "spider-7"}, ctx)
    client.call_tool.assert_not_awaited()


@pytest.mark.asyncio
async def test_owned_native_stop_uses_durable_job_and_confirms_remote_state(service, client, ctx):
    current = job(service, client, ctx)
    service._update(current.id, client.name, {"status": "running"})
    service.register_cancel_handler(client.name, lambda current: adapter._confirm_zap_stop(client, current))
    client.call_tool.side_effect = [response("Spider plan stopped"), response("Scan spider-7: stopped\nProgress: 100%")]
    result = await adapter._zap_tool(service, client, "zap_stop_spider", {"scan_id": "spider-7"}, ctx)
    saved = service.get(current.id, connector_id=client.name)
    assert saved.status == "cancelled" and saved.remote_stop_confirmed is True
    assert [call.args for call in client.call_tool.await_args_list] == [
        ("zap_stop_spider", {"scan_id": "spider-7"}), ("zap_get_spider_status", {"scan_id": "spider-7"}),
    ]
    assert json.loads(result.output)["job"]["id"] == current.id


@pytest.mark.asyncio
@pytest.mark.parametrize("progress,expected", [(49, "unknown"), (100, "succeeded")])
async def test_native_stopped_requires_100_percent_for_natural_completion(service, client, ctx, public_dns, progress, expected):
    client.call_tool.side_effect = [response("Context created"), response("Spider started (scan_id: spider-8)"),
        response(f"Scan spider-8: stopped\nProgress: {progress}%")]
    result = await adapter._zap_tool(service, client, "zap_start_spider", {"target": "https://approved.example/app"}, ctx)
    job_id = json.loads(result.output)["job"]["id"]
    await asyncio.wait_for(service._tasks[job_id], timeout=1)
    saved = service.get(job_id, connector_id=client.name)
    assert saved.status == expected
    assert saved.external_id == "spider-8"
    assert saved.scope_snapshot == ["https://approved.example/app"]
    assert saved.error_code == ("security_remote_status_unknown" if expected == "unknown" else None)
    start_args = client.call_tool.await_args_list[1].args[1]
    assert start_args["target"].startswith("sxy-")
    assert not start_args["target"].startswith("https://")


@pytest.mark.asyncio
async def test_report_waits_for_passive_queue_and_overrides_untrusted_path(service, client, ctx, tmp_path, monkeypatch):
    source = tmp_path / "mounted-reports"
    source.mkdir()
    monkeypatch.setenv("SUXIAOYOU_ZAP_REPORT_ROOT", str(source))
    monkeypatch.setenv("SUXIAOYOU_ZAP_REMOTE_REPORT_ROOT", "/scanner/reports")
    deliver = AsyncMock()
    monkeypatch.setattr(adapter, "_deliver", deliver)
    monkeypatch.setattr(adapter.asyncio, "sleep", AsyncMock())
    queued = [2, 0]

    async def remote(name, args):
        if name == "zap_get_passive_scan_status":
            return response(f"Passive scan: idle\nRecords to scan: {queued.pop(0)}")
        assert name == "zap_generate_report"
        assert queued == []
        assert args["template"] == "traditional-json"
        assert re.fullmatch(r"/scanner/reports/zap-[0-9a-f]{32}\.html", args["file_path"])
        basename = Path(args["file_path"]).name
        (source / basename).write_text(json.dumps({"insights": ["never export"], "sequences": ["never export"],
            "site": [{"@name": "https://approved.example", "alerts": [{"name": "<script>finding</script>",
                "instances": [{"uri": "https://approved.example/app"}, {"uri": "https://approved.example/sibling"}]}]}]}))
        return response("Report generated")

    client.call_tool.side_effect = remote
    result = await adapter._zap_tool(service, client, "zap_generate_report", {
        "template": "traditional-html", "file_path": "/tmp/user-selected-secret.html", "title": "<script>title</script>"}, ctx)
    assert [call.args[0] for call in client.call_tool.await_args_list] == [
        "zap_get_passive_scan_status", "zap_get_passive_scan_status", "zap_generate_report",
    ]
    artifact = result.metadata["artifact_files"][0]
    path = Path(artifact["path"])
    assert path.parent == Path(ctx.workspace) / "security-reports"
    assert path.stat().st_mode & 0o777 == 0o600
    body = path.read_text()
    assert "Content-Security-Policy" in body and "<script>" not in body
    assert "sibling" not in body and "never export" not in body
    assert result.attachments == [{"type": "file", **artifact}]
    deliver.assert_awaited_once_with(ctx, artifact, "security-zap__zap_generate_report")


@pytest.mark.asyncio
async def test_alert_resource_is_scoped_projection_not_global_native_read(service, client, ctx, tmp_path, monkeypatch):
    source = tmp_path / "mounted-reports"
    source.mkdir()
    monkeypatch.setenv("SUXIAOYOU_ZAP_REPORT_ROOT", str(source))
    monkeypatch.setenv("SUXIAOYOU_ZAP_REMOTE_REPORT_ROOT", "/scanner/reports")

    async def remote(name, args):
        if name == "zap_get_passive_scan_status":
            return response("Passive scan: idle\nRecords to scan: 0")
        assert name == "zap_generate_report"
        assert args["template"] == "traditional-json"
        (source / Path(args["file_path"]).name).write_text(json.dumps({"site": [
            {"@name": "https://approved.example", "alerts": [{"name": "Current", "instances": [
                {"uri": "https://approved.example/app"}, {"uri": "https://approved.example/sibling"}]}]},
            {"@name": "https://previous.example", "alerts": [{"instances": [{"uri": "https://previous.example"}]}]},
        ], "insights": ["private old context"]}))
        return response("Report generated")

    client.call_tool.side_effect = remote
    result = await adapter._zap_tool(service, client, "zap_read_resource", {"uri": "zap://alerts"}, ctx)
    assert [call.args[0] for call in client.call_tool.await_args_list] == ["zap_get_passive_scan_status", "zap_generate_report"]
    assert "sibling" not in result.output and "previous.example" not in result.output
    assert "private old context" not in result.output
    assert json.loads(result.output)["sites"][0]["alerts"][0]["count"] == "1"


@pytest.mark.asyncio
@pytest.mark.parametrize("root", ["relative/reports", "/scanner/../reports"])
async def test_invalid_remote_mount_is_rejected_before_mcp(service, client, ctx, monkeypatch, root):
    monkeypatch.setenv("SUXIAOYOU_ZAP_REMOTE_REPORT_ROOT", root)
    with pytest.raises(adapter.ScanPolicyError, match="security_report_mount_required"):
        await adapter._zap_tool(service, client, "zap_generate_report", {"template": "traditional-json"}, ctx)
    client.call_tool.assert_not_awaited()
