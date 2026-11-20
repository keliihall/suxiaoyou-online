#!/usr/bin/env python3
"""Real ZAP MCP/TLS/Unicode/passive-report acceptance on our own loopback target.

No supplied target URL is accepted. Optional traditional spider checks use only
two HTTP servers created here on loopback. Active scanning is never called.
Requires Python 3.12, Java 17+, and deploy/cloud/prepare-zap.py output.
"""
from __future__ import annotations

import argparse
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import http.client
import json
import os
from pathlib import Path
import re
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time


ROOT = Path(__file__).resolve().parents[1]


def unused_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Target(BaseHTTPRequestHandler):
    requests = 0
    spider_mode = False
    slow_mode = False
    outside_port = 0

    def do_GET(self) -> None:
        type(self).requests += 1
        links = ""
        if self.spider_mode and self.path == "/":
            links = (f'<a href="/slow/0">inside</a>' if self.slow_mode else '<a href="/inside">inside</a>')
            links += f'<a href="http://127.0.0.1:{self.outside_port}/forbidden">outside context</a>'
        if self.path.startswith("/slow/"):
            time.sleep(0.3)
            number = int(self.path.split("/")[-1])
            if number < 30:
                links = f'<a href="/slow/{number + 1}">next</a>'
        body = ('<!doctype html><html><head><meta charset="utf-8"><title>苏小有专用测试</title></head><body>仅本机被动验证'
                + links + '</body></html>').encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args) -> None:
        pass


class Mcp:
    def __init__(self, port: int, ca: Path, key: str):
        self.port = port
        self.context = ssl.create_default_context(cafile=str(ca))
        self.key = key
        self.sequence = 0
        self.calls: list[str] = []

    def request(self, method: str, params: dict | None = None, *, auth=True, notification=False):
        self.sequence += 1
        body = {"jsonrpc": "2.0", "method": method}
        if not notification:
            body["id"] = self.sequence
        if params is not None:
            body["params"] = params
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if auth:
            headers["Authorization"] = self.key
        connection = http.client.HTTPSConnection("127.0.0.1", self.port, context=self.context, timeout=20)
        try:
            connection.request("POST", "/", json.dumps(body, ensure_ascii=False).encode(), headers)
            response = connection.getresponse()
            raw = response.read()
            return response.status, json.loads(raw) if raw else None
        finally:
            connection.close()

    def rpc(self, method: str, params: dict | None = None):
        status, result = self.request(method, params)
        if status != 200 or not result or "error" in result:
            raise RuntimeError(f"MCP {method} failed with HTTP {status}")
        return result["result"]

    def tool(self, name: str, arguments: dict | None = None):
        self.calls.append(name)
        result = self.rpc("tools/call", {"name": name, "arguments": arguments or {}})
        if result.get("isError"):
            raise RuntimeError(f"ZAP tool failed: {name}")
        return result


def text(result) -> str:
    return "\n".join(c.get("text", "") for c in result.get("content", []) if c.get("type") == "text")


def spider_acceptance(client: Mcp, target: str) -> dict:
    class Outside(Target):
        requests = 0
        spider_mode = False
    outside = ThreadingHTTPServer(("127.0.0.1", 0), Outside)
    thread = threading.Thread(target=outside.serve_forever, daemon=True)
    thread.start()
    Target.spider_mode, Target.outside_port = True, outside.server_port
    try:
        name = "苏小有范围受限爬虫"
        allow = re.escape(target.rstrip("/")) + r"(?:[/?].*)?"
        exclude = "^(?!" + allow + "$).*"
        context = text(client.tool("zap_create_context", {"name": name, "url": target,
            "include_regexes": ["^" + allow + "$"], "exclude_regexes": [exclude]}))
        start = text(client.tool("zap_start_spider", {"target": name}))
        match = re.search(r"scan_id:\s*([^\s)]+)", start)
        if not match:
            raise AssertionError("Missing actual spider scan_id: " + start)
        scan_id = match.group(1)
        deadline = time.monotonic() + 30
        statuses = []
        while True:
            status = text(client.tool("zap_get_spider_status", {"scan_id": scan_id}))
            statuses.append(status)
            if "Progress: 100%" in status:
                break
            if time.monotonic() > deadline:
                raise TimeoutError("Local spider did not finish")
            time.sleep(0.1)
        if Outside.requests:
            raise AssertionError("Spider crossed the context boundary to our second loopback port")
        # A second scan gets a slow finite link chain, then an explicit stop.
        Target.slow_mode = True
        start_stop = text(client.tool("zap_start_spider", {"target": name}))
        match = re.search(r"scan_id:\s*([^\s)]+)", start_stop)
        if not match:
            raise AssertionError("Missing cancelable spider scan_id")
        stopped_id = match.group(1)
        before_stop = text(client.tool("zap_get_spider_status", {"scan_id": stopped_id}))
        if ": running" not in before_stop:
            raise AssertionError("Second dedicated spider finished before explicit stop could be tested")
        stop = text(client.tool("zap_stop_spider", {"scan_id": stopped_id}))
        deadline = time.monotonic() + 10
        while True:
            after_stop = text(client.tool("zap_get_spider_status", {"scan_id": stopped_id}))
            if "Progress: 100%" in after_stop:
                break
            if time.monotonic() > deadline:
                raise TimeoutError("Stopped local spider remained running")
            time.sleep(0.1)
        if Outside.requests:
            raise AssertionError("Stopped spider crossed context boundary")
        return {"status": "passed", "create_context": context, "exclude_regex": exclude,
                "start": start, "completion_statuses": statuses, "cancel_start": start_stop,
                "before_stop": before_stop, "stop": stop, "after_stop": after_stop,
                "off_scope_loopback_target_requests": Outside.requests,
                "note": "Native 100% is called stopped for both completion and cancellation"}
    finally:
        Target.spider_mode, Target.slow_mode = False, False
        outside.shutdown()
        outside.server_close()


def run(zap_dir: Path, java_bin: Path, evidence_dir: Path, with_spider: bool = False) -> dict:
    evidence_dir.mkdir(parents=True, exist_ok=True)
    descriptor = json.loads((zap_dir / "scanner-build.json").read_text())
    server = ThreadingHTTPServer(("127.0.0.1", 0), Target)
    target_thread = threading.Thread(target=server.serve_forever, daemon=True)
    target_thread.start()
    process = None
    Target.requests = 0
    try:
        with tempfile.TemporaryDirectory(prefix="sxy-zap-acceptance-") as temporary:
            state = Path(temporary) / "scanner"
            mcp_port, proxy_port = unused_port(), unused_port()
            env = {k: v for k, v in os.environ.items() if k.lower() not in
                   ("http_proxy", "https_proxy", "all_proxy", "no_proxy")}
            env["PATH"] = str(java_bin) + os.pathsep + env.get("PATH", "")
            with (evidence_dir / "startup.log").open("w") as log:
                process = subprocess.Popen([sys.executable, str(ROOT / "deploy/cloud/zap-worker.py"),
                    "--state-root", str(state), "--zap-dir", str(zap_dir), "--mcp-port", str(mcp_port),
                    "--proxy-port", str(proxy_port)], env=env, stdout=log, stderr=log, start_new_session=True)
                deadline = time.monotonic() + 90
                while True:
                    if process.poll() is not None:
                        raise RuntimeError("ZAP exited during startup; inspect startup.log")
                    try:
                        client = Mcp(mcp_port, state / "ca.pem", (state / "mcp.key").read_text().strip())
                        if client.request("tools/list", auth=False)[0] == 401:
                            break
                    except (OSError, ValueError, http.client.HTTPException):
                        pass
                    if time.monotonic() > deadline:
                        raise TimeoutError("ZAP MCP did not become ready")
                    time.sleep(0.25)
                # An explicit trust anchor must be needed; never use verify=False.
                untrusted_rejected = False
                try:
                    conn = http.client.HTTPSConnection("127.0.0.1", mcp_port, timeout=5)
                    conn.request("POST", "/", b"{}")
                    conn.getresponse()
                except ssl.SSLCertVerificationError:
                    untrusted_rejected = True
                finally:
                    conn.close()
                if not untrusted_rejected:
                    raise AssertionError("Untrusted ZAP TLS certificate was accepted")
                plain = http.client.HTTPConnection("127.0.0.1", mcp_port, timeout=5)
                plain.request("POST", "/", b"{}")
                response = plain.getresponse()
                secure_only = response.status == 403
                response.read()
                plain.close()
                if not secure_only:
                    raise AssertionError("MCP accepted cleartext HTTP")
                init = client.rpc("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                    "clientInfo": {"name": "suxiaoyou-real-acceptance", "version": "1"}})
                if client.request("notifications/initialized", notification=True)[0] != 202:
                    raise AssertionError("MCP initialized notification failed")
                tools = client.rpc("tools/list")
                (evidence_dir / "tools.json").write_text(json.dumps(tools, ensure_ascii=False, indent=2) + "\n")
                version = client.tool("zap_version")
                info = client.tool("zap_info")
                target = f"http://127.0.0.1:{server.server_port}/"
                context_name = "苏小有本机验收"
                client.tool("zap_create_context", {"name": context_name, "url": target})
                contexts = client.tool("zap_read_resource", {"uri": "zap://contexts"})
                if context_name not in text(contexts):
                    raise AssertionError("Chinese MCP argument/response did not roundtrip")
                # Exactly one manually issued GET passes through the loopback proxy.
                proxy = http.client.HTTPConnection("127.0.0.1", proxy_port, timeout=10)
                proxy.request("GET", target)
                proxied = proxy.getresponse()
                body = proxied.read()
                proxy.close()
                if proxied.status != 200 or "仅本机被动验证" not in body.decode():
                    raise AssertionError(f"Own local target was not fetched through ZAP: HTTP {proxied.status}, "
                                         + body.decode(errors="replace")[:300])
                if Target.requests != 1:
                    raise AssertionError("Unexpected manually issued target request count")
                spider = spider_acceptance(client, target) if with_spider else None
                deadline = time.monotonic() + 30
                while True:
                    queue = text(client.tool("zap_get_passive_scan_status"))
                    match = re.search(r"Records to scan:\s*(\d+)", queue)
                    pending = int(match.group(1)) if match else -1
                    if pending == 0:
                        break
                    if time.monotonic() > deadline:
                        raise TimeoutError("Passive queue did not drain: " + queue[:100])
                    time.sleep(0.2)
                alerts = client.tool("zap_read_resource", {"uri": "zap://alerts"})
                report = state / "reports/中文被动报告.json"
                title = "苏小有中文被动验收报告"
                client.tool("zap_generate_report", {"file_path": str(report),
                    "template": "traditional-json", "title": title})
                raw_report = report.read_bytes()
                (evidence_dir / "report.json").write_bytes(raw_report)
                parsed_report = json.loads(raw_report)
                if not any(site.get("@name") == target.rstrip("/") and site.get("alerts")
                           for site in parsed_report.get("site", [])):
                    raise AssertionError("Actual passive JSON report has no target findings")
                # traditional-json deliberately omits the display title; the HTML
                # template is the separate actual Unicode title/report check.
                html_report = state / "reports/中文被动报告.html"
                client.tool("zap_generate_report", {"file_path": str(html_report),
                    "template": "traditional-html", "title": title})
                html_bytes = html_report.read_bytes()
                (evidence_dir / "report.html").write_bytes(html_bytes)
                if title not in html_bytes.decode() or target.rstrip("/") not in html_bytes.decode():
                    raise AssertionError("Actual Chinese HTML report or target missing")
                if not with_spider and Target.requests != 1:
                    raise AssertionError("Unexpected request count to dedicated target")
                log.flush()
                startup = (evidence_dir / "startup.log").read_text()
                if client.key in startup or (state / "api.key").read_text().strip() in startup:
                    raise AssertionError("Upstream startup leaked scanner credentials")
                result = {"status": "passed", "kind": "real_zap_mcp_loopback_acceptance",
                    "sources": descriptor, "initialize": init,
                    "tool_names": [t["name"] for t in tools["tools"]], "tool_count": len(tools["tools"]),
                    "version": version, "info": info, "unauthorized_http": 401,
                    "cleartext_rejected": secure_only, "untrusted_tls_rejected": untrusted_rejected,
                    "tls_verification": "verified with tenant-private CA; hostname checked",
                    "unicode_context_roundtrip": True, "unicode_report": True,
                    "startup_log_has_no_credentials": True,
                    "target": "ephemeral loopback-only HTTP server created by this script",
                    "target_requests": Target.requests, "manual_proxy_requests": 1,
                    "active_scan_calls": 0, "spider_start_calls": 2 if with_spider else 0,
                    "traditional_spider": spider,
                    "passive_alerts": alerts, "tool_calls": client.calls,
                    "report_sha256": hashlib.sha256(raw_report).hexdigest(),
                    "report_bytes": len(raw_report),
                    "html_report_sha256": hashlib.sha256(html_bytes).hexdigest(),
                    "html_report_bytes": len(html_bytes)}
                (evidence_dir / "acceptance.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
                return result
    finally:
        if process and process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)
        server.shutdown()
        server.server_close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--zap-dir", type=Path, required=True)
    parser.add_argument("--java-bin", type=Path, required=True)
    parser.add_argument("--evidence-dir", type=Path, required=True)
    parser.add_argument("--with-spider", action="store_true")
    args = parser.parse_args()
    result = run(args.zap_dir.resolve(), args.java_bin.resolve(), args.evidence_dir.resolve(), args.with_spider)
    print(json.dumps({k: result[k] for k in ("status", "tool_count", "target_requests",
        "unicode_context_roundtrip", "unicode_report", "report_sha256", "report_bytes")}))


if __name__ == "__main__":
    main()
