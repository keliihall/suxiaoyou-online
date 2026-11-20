#!/usr/bin/env python3
"""Real Online adapter -> durable job -> ZAP -> previewable file acceptance.

Run with the backend Python 3.12 environment and a running private ZAP worker.
Uses only an ephemeral loopback HTTP target created here; no target argument.
Required deployment env: SUXIAOYOU_ZAP_MCP_URL, *_MCP_CA_BUNDLE,
SUXIAOYOU_ZAP_MCP_KEY_FILE, SUXIAOYOU_ZAP_REPORT_ROOT,
SUXIAOYOU_ZAP_REMOTE_REPORT_ROOT. Prints no key or raw upstream diagnostics.
"""
from __future__ import annotations

import asyncio
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))


class Target(BaseHTTPRequestHandler):
    requests = 0

    def do_GET(self):
        type(self).requests += 1
        content = '<html><head><title>苏小有 MCP 专用测试</title></head><body>本机测试</body></html>'.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, *_args):
        pass


async def run():
    from mcp.types import Tool
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    from app.models import Base, Session, SessionFile
    from app.mcp.client import McpClient
    from app.mcp.tool_wrapper import McpToolWrapper
    from app.connector.security_integrations import get_security_profile
    from app.security_scanning.jobs import SecurityScanJobService
    from app.security_scanning.runtime import set_job_service

    required = ("SUXIAOYOU_ZAP_MCP_URL", "SUXIAOYOU_SECURITY_MCP_CA_BUNDLE", "SUXIAOYOU_ZAP_MCP_KEY_FILE",
                "SUXIAOYOU_ZAP_REPORT_ROOT", "SUXIAOYOU_ZAP_REMOTE_REPORT_ROOT")
    if any(not os.environ.get(name) for name in required):
        raise RuntimeError("Private scanner deployment environment is incomplete")
    # This process alone authorizes the dedicated loopback target it creates.
    os.environ["SUXIAOYOU_SECURITY_TARGET_CIDRS"] = "127.0.0.0/8"
    target = ThreadingHTTPServer(("127.0.0.1", 0), Target)
    threading.Thread(target=target.serve_forever, daemon=True).start()
    try:
        with tempfile.TemporaryDirectory(prefix="sxy-online-mcp-") as directory:
            workspace = Path(directory) / "workspace"
            workspace.mkdir(mode=0o700)
            workspace = workspace.resolve()
            engine = create_async_engine("sqlite+aiosqlite:///:memory:")
            async with engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
            factory = async_sessionmaker(engine, expire_on_commit=False)
            async with factory() as db:
                db.add(Session(id="smoke-session", directory=str(workspace)))
                await db.commit()
            service = SecurityScanJobService(Path(directory) / "jobs/jobs.sqlite3")
            set_job_service(service)
            url = f"http://127.0.0.1:{target.server_port}"
            profile = get_security_profile("zap")
            client = McpClient("security-zap", {**profile, "type": "remote", "integration": "zap",
                "transport": "streamable_http", "timeout": 30, "tool_timeout": 30,
                "allowed_targets": [url], "max_job_seconds": 60})
            ctx = SimpleNamespace(session_id="smoke-session", workspace=str(workspace),
                                  _app_state={"session_factory": factory})
            try:
                await client.connect()
                if client.status != "connected":
                    raise RuntimeError("Real MCP connection failed")
                tools = {t.name: t for t in client.list_tools()}
                start = McpToolWrapper(client, tools["zap_start_spider"])
                assert start.requires_approval
                initial = await start.execute({"target": url}, ctx)
                assert initial.success, initial.error
                job_id = initial.metadata["security_job_id"]
                deadline = asyncio.get_running_loop().time() + 65
                while True:
                    job = service.get(job_id, connector_id=client.name)
                    if job.status not in {"queued", "running", "cancel_requested"}:
                        break
                    if asyncio.get_running_loop().time() > deadline:
                        raise RuntimeError("Real scan deadline exceeded")
                    await asyncio.sleep(0.25)
                assert job.status == "succeeded", job.status
                assert job.external_id and Target.requests > 0
                report = await McpToolWrapper(client, tools["zap_generate_report"]).execute({
                    "file_path": "/model-path-is-ignored.json", "template": "traditional-json", "title": "苏小有真实联调",
                }, ctx)
                assert report.success, report.error
                path = Path(report.attachments[0]["path"])
                content = path.read_bytes()
                parsed = json.loads(content)
                assert path.is_relative_to(workspace) and parsed.get("sites")
                assert {site["origin"] for site in parsed["sites"]} == {url}
                async with factory() as db:
                    rows = list((await db.scalars(select(SessionFile))).all())
                    assert len(rows) == 1 and rows[0].file_type == "deliverable" and rows[0].file_path == str(path)
                html_report = await McpToolWrapper(client, tools["zap_generate_report"]).execute({
                    "file_path": "/also-ignored.html", "template": "traditional-html", "title": "苏小有 <script>不可执行</script>",
                }, ctx)
                assert html_report.success, html_report.error
                html_content = Path(html_report.attachments[0]["path"]).read_bytes()
                assert b"Content-Security-Policy" in html_content and b"<script>" not in html_content
                async with factory() as db:
                    rows = list((await db.scalars(select(SessionFile))).all())
                    assert len(rows) == 2 and all(row.file_type == "deliverable" for row in rows)
                blocked = await start.execute({"target": "http://127.0.0.1:1"}, ctx)
                assert not blocked.success and len(service.list_jobs(client.name)) == 1
                return {"status": "passed", "kind": "real_online_adapter_acceptance", "tools_discovered": len(tools),
                        "durable_job_status": job.status, "external_id_recorded": True,
                        "dedicated_loopback_target_requests": Target.requests,
                        "out_of_scope_blocked_before_job": True,
                        "report_imported": True, "deliverable_database_record": True,
                        "report_bytes": len(content), "report_sha256": hashlib.sha256(content).hexdigest(),
                        "html_preview_report_bytes": len(html_content), "html_preview_content_escaped": True,
                        "custom_mcp_approval_floor": True, "active_scans": 0, "third_party_targets": 0}
            finally:
                await service.shutdown()
                await client.close()
                await engine.dispose()
                set_job_service(None)
    finally:
        target.shutdown()
        target.server_close()


if __name__ == "__main__":
    print(json.dumps(asyncio.run(run()), ensure_ascii=False, indent=2))
