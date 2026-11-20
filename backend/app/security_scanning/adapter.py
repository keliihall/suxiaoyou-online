"""Scoped adapters for external scanners. Tool descriptions cannot grant scope.

Scanning calls detach from the chat turn only after admission and a durable
authorization snapshot. Lost or unconfirmed remote work is never replayed.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import os
from pathlib import PurePosixPath
import re
import socket
import uuid
from urllib.parse import urlsplit

from app.connector.security_integrations import normalize_target, private_target_allowed, target_in_scope
from app.security_scanning.artifacts import (
    import_inline_report, import_zap_report, read_zap_report, scoped_zap_report, register_deliverable,
)
from app.security_scanning.runtime import get_job_service
from app.tool.base import ToolResult

_ZAP_START = {
    "zap_start_spider": ("zap_get_spider_status", "zap_stop_spider", r"spider-\d+"),
    "zap_start_active_scan": ("zap_get_active_scan_status", "zap_stop_active_scan", r"ascan-\d+"),
    "zap_start_ajax_spider": ("zap_get_ajax_spider_status", "zap_stop_ajax_spider", r"ajaxspider-\d+"),
}
_PEN_GLOBAL = {"list_scan_profiles", "check_dependencies", "calculate_cvss40"}
_PEN_BLOCKED = {"scan_repository", "scan_sast", "sast_status", "analyze_response", "compare_scans",
                "list_scan_history", "export_report", "capture_evidence", "get_unified_findings",
                "recon_active"}
_FORBIDDEN = {"credentials", "headers", "llm_config", "repos", "attached_repos", "output_dir",
              "command", "shell", "proxy", "callback_url", "webhook_url", "api_base", "auth_token",
              "install_command", "executable", "script", "file_path", "path"}
_PEN_PARAMETERS = {
    "list_scan_profiles": set(),
    "check_dependencies": {"install_missing"},
    "calculate_cvss40": {"vector"},
    "pentest_init": {"target_url", "exclude_paths", "test_depth"},
    "pentest_status": {"session_id"},
    "pentest_configure": {"session_id", "updates"},
    "recon_passive": {"session_id", "techniques"},
    "recon_api_discovery": {"session_id", "api_type"},
    "scan_injection": {"session_id", "types", "endpoints"},
    "scan_auth": {"session_id", "types"},
    "scan_authz": {"session_id", "types"},
    "scan_client_side": {"session_id", "types"},
    "scan_infrastructure": {"session_id", "types"},
    "scan_api": {"session_id", "types"},
    "scan_file_handling": {"session_id"},
    "scan_business_logic": {"session_id", "types"},
    "scan_waf": {"session_id", "endpoints"},
    "scan_advanced": {"session_id", "types", "endpoints"},
    "scan_websocket": {"session_id", "websocket_urls"},
    "scan_oauth": {"session_id", "oauth_endpoint", "types"},
    "scan_dom_xss": {"session_id"},
    "get_findings": {"session_id", "severity", "category", "owasp_category"},
    "generate_report": {"session_id", "report_type", "format", "compliance_frameworks"},
    "verify_finding": {"session_id", "finding_id", "status", "notes"},
}
_PEN_SUCCESS = {"success", "succeeded", "complete", "completed", "done", "finished", "ok"}
_PEN_READ_ONLY = _PEN_GLOBAL | {"pentest_status", "get_findings", "verify_finding", "pentest_configure"}


class ScanPolicyError(ValueError):
    pass


def security_tool_schema(client, tool) -> dict:
    """Advertise only the arguments this Online adapter actually supports."""
    from copy import deepcopy
    schema = deepcopy(tool.inputSchema) if isinstance(tool.inputSchema, dict) else {}
    properties = schema.get("properties", {})
    required = schema.get("required", [])
    if client.config.get("integration") == "pencheff" and tool.name in _PEN_PARAMETERS:
        allowed = _PEN_PARAMETERS[tool.name]
        properties = {key: value for key, value in properties.items() if key in allowed}
        required = [key for key in required if key in properties]
        if "install_missing" in properties:
            properties["install_missing"] = {"type": "boolean", "enum": [False]}
    elif tool.name == "zap_create_context":
        properties = {"url": properties.get("url", {"type": "string"})}
        required = ["url"]
    elif tool.name == "zap_generate_report":
        properties = {"template": {"type": "string", "enum": ["traditional-html", "traditional-json"]},
                      "title": {"type": "string", "maxLength": 200}}
        required = ["template"]
    elif tool.name == "zap_read_resource":
        properties = {"uri": {"type": "string", "enum": ["zap://alerts", "zap://scan-policies", "zap://report-templates"]}}
        required = ["uri"]
    return {**schema, "type": "object", "properties": properties, "required": required,
            "additionalProperties": False}


def result_data(client, result) -> dict:
    text = "\n".join(client.scrub_sensitive_text(item.text) for item in result.content if item.type == "text")
    if result.isError:
        # Raw scanner diagnostics may include requests, credentials or local paths.
        raise ScanPolicyError("security_remote_tool_failed")
    structured = getattr(result, "structuredContent", None)
    data = None
    if structured:
        data = json.loads(client.scrub_sensitive_text(json.dumps(structured, ensure_ascii=False)))
    else:
        try:
            data = json.loads(text)
        except (ValueError, TypeError):
            pass
    if isinstance(data, dict):
        status = str(data.get("status", "")).strip().lower().replace("-", "_").replace(" ", "_")
        if (data.get("error") or data.get("errors")
                or ("success" in data and data["success"] is not True)
                or ("ok" in data and data["ok"] is not True)
                or status in {"failed", "failure", "error", "cancelled", "canceled", "timeout", "timed_out", "partial", "partial_success"}):
            raise ScanPolicyError("security_remote_tool_failed")
    return {"text": text[:900_000], "data": data}


async def approved_target(value: str, scopes: list[str]) -> str:
    if not scopes:
        raise ScanPolicyError("security_scope_required")
    try:
        target = normalize_target(value)
        if not target_in_scope(target, scopes):
            raise ValueError()
        parsed = urlsplit(target)
        try:
            addresses = [str(ipaddress.ip_address(parsed.hostname))]
        except ValueError:
            entries = await asyncio.get_running_loop().getaddrinfo(
                parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80),
                type=socket.SOCK_STREAM,
            )
            addresses = list({entry[4][0] for entry in entries})
        if not addresses or any(not private_target_allowed(ip) for ip in addresses):
            raise ValueError()
        return target
    except (ValueError, OSError, UnicodeError) as exc:
        raise ScanPolicyError("security_target_not_allowed") from exc


def context_arguments(target: str) -> dict:
    # ZAP 0.4 implicitly adds url + '.*'. Its exclude pattern must also close
    # regex metacharacters, sibling path prefixes and alternate authorities.
    allowed = re.escape(target) + r"(?:[/?].*)?$"
    return {"name": "sxy-" + uuid.uuid4().hex, "url": target,
            "include_regexes": [], "exclude_regexes": ["^(?!" + allowed + ").*"]}


def _scopes(client) -> list[str]:
    return list(client.config.get("allowed_targets", []))


def _owned_binding(service, client, external_id: str, session_id: str) -> dict:
    binding = service.get_remote_session(connector_id=client.name, external_id=external_id)
    if not binding or binding["session_id"] != session_id:
        raise ScanPolicyError("security_session_not_owned")
    for scope in binding["scope_snapshot"]:
        if not target_in_scope(scope, _scopes(client)):
            raise ScanPolicyError("security_target_not_allowed")
    return binding


def _check_pen_args(name: str, args: dict) -> None:
    allowed = _PEN_PARAMETERS.get(name)
    if name in _PEN_BLOCKED or allowed is None or set(args) - allowed:
        raise ScanPolicyError("security_argument_not_supported")
    required = {"session_id"} if "session_id" in allowed else set()
    required |= {"target_url"} if name == "pentest_init" else set()
    required |= {"vector"} if name == "calculate_cvss40" else set()
    required |= {"finding_id", "status"} if name == "verify_finding" else set()
    required |= {"updates"} if name == "pentest_configure" else set()
    if any(not args.get(key) for key in required):
        raise ScanPolicyError("security_argument_not_supported")

    def validate(value, *, key="", level=0):
        if level > 5:
            raise ScanPolicyError("security_argument_not_supported")
        if isinstance(value, dict):
            if key != "updates" or set(value) - {"depth", "exclude_paths"}:
                raise ScanPolicyError("security_argument_not_supported")
            for child_key, child in value.items():
                if child_key.lower() in _FORBIDDEN:
                    raise ScanPolicyError("security_argument_not_supported")
                validate(child, key=child_key, level=level + 1)
        elif isinstance(value, list):
            if len(value) > 50 or any(not isinstance(child, str) for child in value):
                raise ScanPolicyError("security_argument_not_supported")
            for child in value:
                validate(child, key=key, level=level + 1)
        elif value is not None:
            if key == "install_missing":
                if value is not False:
                    raise ScanPolicyError("security_argument_not_supported")
            elif (not isinstance(value, str) or len(value) > (8192 if key == "notes" else 2048)
                    or any(ord(char) < 32 for char in value)):
                raise ScanPolicyError("security_argument_not_supported")
        if key in {"depth", "test_depth"} and (not isinstance(value, str) or value not in {"quick", "standard", "deep"}):
            raise ScanPolicyError("security_argument_not_supported")
        if key in {"types", "endpoints", "websocket_urls", "techniques", "exclude_paths", "compliance_frameworks"} and value is not None and not isinstance(value, (list, str)):
            raise ScanPolicyError("security_argument_not_supported")

    for key, value in args.items():
        if key.lower() in _FORBIDDEN:
            raise ScanPolicyError("security_argument_not_supported")
        if key in {"types", "endpoints", "websocket_urls", "techniques", "exclude_paths", "compliance_frameworks"} and value is not None and not isinstance(value, list):
            raise ScanPolicyError("security_argument_not_supported")
        if key not in {"updates", "install_missing", "types", "endpoints", "websocket_urls", "techniques", "exclude_paths", "compliance_frameworks"} and value is not None and not isinstance(value, str):
            raise ScanPolicyError("security_argument_not_supported")
        if key == "updates" and not isinstance(value, dict):
            raise ScanPolicyError("security_argument_not_supported")
        if key == "install_missing" and value is not False:
            raise ScanPolicyError("security_argument_not_supported")
        validate(value, key=key)
    if args.get("format", "markdown") not in {"markdown", "json"}:
        raise ScanPolicyError("security_report_format_not_supported")
    if args.get("report_type", "full") not in {"full", "executive", "technical"}:
        raise ScanPolicyError("security_argument_not_supported")
    if name == "verify_finding" and args.get("status") not in {"true_positive", "false_positive", "true_negative", "false_negative", "unverified"}:
        raise ScanPolicyError("security_argument_not_supported")


async def _validate_pen_urls(value, scopes: list[str], *, key: str = "") -> None:
    """Validate nested URL fields independently of remote-supplied schemas."""
    url_field = key in {"url", "urls", "target", "targets", "endpoint", "endpoints"} or key.endswith(("_url", "_urls", "_endpoint", "_endpoints"))
    if value is None:
        return
    if isinstance(value, dict):
        for child_key, child in value.items():
            await _validate_pen_urls(child, scopes, key=str(child_key).lower())
    elif isinstance(value, list):
        for child in value:
            await _validate_pen_urls(child, scopes, key=key)
    elif url_field:
        if not isinstance(value, str):
            raise ScanPolicyError("security_target_not_allowed")
        # WebSocket transport uses the identical host/port/path authorization
        # boundary as its corresponding HTTP(S) origin. Keep the original URI
        # for the remote scanner, and validate only this mapped scope.
        mapped = value
        scheme = urlsplit(value).scheme.lower()
        if scheme in {"ws", "wss"}:
            mapped = ("https" if scheme == "wss" else "http") + value[value.index(":"):]
        await approved_target(mapped, scopes)


async def _deliver(ctx, artifact: dict, tool_id: str) -> None:
    state = getattr(ctx, "_app_state", {})
    factory = state.get("session_factory")
    if factory is None:
        raise ScanPolicyError("security_delivery_unavailable")
    await register_deliverable(factory, ctx.session_id, artifact, tool_id)


def _job_result(job) -> ToolResult:
    artifacts = job.artifacts
    return ToolResult(
        output=json.dumps({"job": job.to_public_dict(), "result": job.result_snapshot}, ensure_ascii=False),
        metadata={"security_job_id": job.id, "artifact_files": artifacts},
        attachments=[{"type": "file", **a} for a in artifacts],
    )


async def _confirm_zap_stop(client, job):
    tools = _ZAP_START.get(job.tool_name)
    if not tools or not job.external_id:
        return False
    status_tool, stop_tool, _ = tools
    result_data(client, await client.call_tool(stop_tool, {"scan_id": job.external_id}))
    status = result_data(client, await client.call_tool(status_tool, {"scan_id": job.external_id}))
    return bool(re.search(r"\bstopped\b", status["text"], re.I))


def bind_security_client(client) -> None:
    if client.config.get("integration") != "zap":
        return
    try:
        get_job_service().register_cancel_handler(client.name, lambda job: _confirm_zap_stop(client, job))
    except RuntimeError:
        # Unit/embedding managers may have no engine lifespan. Tool execution
        # still fails closed until the private durable service is installed.
        pass


async def execute_security_tool(client, tool, args: dict, ctx) -> ToolResult:
    """Called only after the existing custom-MCP approval floor has passed."""
    service = get_job_service()
    name = tool.name
    try:
        if not ctx.session_id or not ctx.workspace:
            raise ScanPolicyError("security_workspace_required")
        if name in {"security_job_status", "security_job_cancel"}:
            job = service.get(str(args.get("job_id", "")), connector_id=client.name)
            if not job or job.session_id != ctx.session_id:
                raise ScanPolicyError("security_job_not_found")
            if name == "security_job_cancel":
                job = await service.cancel(job.id, connector_id=client.name)
            return _job_result(job)
        if set(args) - set((tool.inputSchema or {}).get("properties", {})):
            raise ScanPolicyError("security_argument_not_supported")
        if client.config["integration"] == "zap":
            return await _zap_tool(service, client, name, args, ctx)
        return await _pen_tool(service, client, name, args, ctx)
    except ScanPolicyError as exc:
        return ToolResult(error=str(exc))
    except Exception as exc:
        # Admission errors expose only their stable code. No upstream exception
        # string is displayed or persisted as a user-visible error.
        code = getattr(exc, "code", "security_operation_failed")
        return ToolResult(error=code)


def _create_job(service, client, name: str, args: dict, ctx, scopes: list[str]):
    return service.create_job(
        connector_id=client.name, session_id=ctx.session_id, tool_name=name,
        args_snapshot=args, scope_snapshot=scopes, workspace=ctx.workspace,
        max_concurrent_jobs=client.config.get("max_concurrent_jobs", 1),
        max_jobs_per_day=client.config.get("max_jobs_per_day", 20),
        max_job_seconds=client.config.get("max_job_seconds", 1800),
    )


async def _zap_context(service, client, target: str, ctx) -> str:
    target = await approved_target(target, _scopes(client))
    config = context_arguments(target)
    result_data(client, await client.call_tool("zap_create_context", config))
    service.bind_remote_session(connector_id=client.name, external_id="context:" + config["name"],
                                session_id=ctx.session_id, scope_snapshot=[target])
    return config["name"]


async def _wait_passive(client) -> None:
    deadline = asyncio.get_running_loop().time() + min(60, client.config.get("tool_timeout", 300))
    while True:
        result = result_data(client, await client.call_tool("zap_get_passive_scan_status", {}))
        match = re.search(r"Records to scan:\s*(\d+)", result["text"])
        if match and int(match.group(1)) == 0:
            return
        if asyncio.get_running_loop().time() > deadline:
            raise ScanPolicyError("security_passive_scan_pending")
        await asyncio.sleep(1)


async def _zap_tool(service, client, name: str, args: dict, ctx) -> ToolResult:
    if "ajax_spider" in name and os.environ.get("SUXIAOYOU_ZAP_BROWSER_ENABLED") != "1":
        raise ScanPolicyError("security_browser_unavailable")
    if name == "zap_create_context":
        if args.get("include_regexes") or args.get("exclude_regexes"):
            raise ScanPolicyError("security_scope_regex_not_supported")
        context = await _zap_context(service, client, args["url"], ctx)
        return ToolResult(output=json.dumps({"context": context}, ensure_ascii=False))
    if name in _ZAP_START:
        target = args["target"]
        if not target.startswith(("http://", "https://")):
            binding = _owned_binding(service, client, "context:" + target, ctx.session_id)
            scopes = binding["scope_snapshot"]
        else:
            target = await approved_target(target, _scopes(client))
            scopes = [target]
        job = _create_job(service, client, name, {"target": target}, ctx, scopes)
        status_tool, stop_tool, identifier = _ZAP_START[name]

        async def stop(current):
            return await _confirm_zap_stop(client, current)

        async def run(current):
            context = target
            if target.startswith(("http://", "https://")):
                context = await _zap_context(service, client, target, ctx)
            result = result_data(client, await client.call_tool(name, {**args, "target": context}))
            match = re.search(identifier, result["text"])
            if not match:
                raise ScanPolicyError("security_scan_identity_missing")
            external_id = match.group(0)
            service.set_external_id(current.id, connector_id=client.name, external_id=external_id)
            while True:
                polled = result_data(client, await client.call_tool(status_tool, {"scan_id": external_id}))
                text = polled["text"]
                if re.search(r"(?:progress|status)\s*[:=]\s*100\b|\b100\s*%", text, re.I):
                    return polled
                if re.search(r"\bstopped\b", text, re.I):
                    service.mark_unknown(current.id, connector_id=client.name, error_code="security_remote_status_unknown")
                    return polled
                await asyncio.sleep(3)

        service.start(job.id, connector_id=client.name, runner=run, cancel_handler=stop)
        return _job_result(service.get(job.id, connector_id=client.name))
    if name.startswith(("zap_stop_", "zap_get_spider_", "zap_get_active_", "zap_get_ajax_")):
        # An arbitrary scan_id must not bypass durable ownership/cancellation.
        owned = service.find_by_external_id(connector_id=client.name, external_id=args.get("scan_id", ""),
                                            session_id=ctx.session_id)
        if not owned:
            raise ScanPolicyError("security_job_not_found")
        if name.startswith("zap_stop_"):
            return _job_result(await service.cancel(owned.id, connector_id=client.name))
    if name == "zap_generate_report":
        if not _scopes(client):
            raise ScanPolicyError("security_scope_required")
        templates = {"traditional-html": ".html", "traditional-json": ".json"}
        suffix = templates.get(args.get("template"))
        if not suffix:
            raise ScanPolicyError("security_report_format_not_supported")
        basename = "zap-" + uuid.uuid4().hex + suffix
        remote_root = os.environ.get("SUXIAOYOU_ZAP_REMOTE_REPORT_ROOT", "/scanner/reports")
        if not PurePosixPath(remote_root).is_absolute() or ".." in PurePosixPath(remote_root).parts:
            raise ScanPolicyError("security_report_mount_required")
        await _wait_passive(client)
        result_data(client, await client.call_tool(name, {**args, "template": "traditional-json",
                                                       "file_path": str(PurePosixPath(remote_root) / basename)}))
        artifact = import_zap_report(ctx.workspace, basename, scopes=_scopes(client), title=str(args.get("title") or "ZAP report"))
        await _deliver(ctx, artifact, client.tool_id(name))
        return ToolResult(output="Report ready.", metadata={"artifact_files": [artifact]},
                          attachments=[{"type": "file", **artifact}])
    if name == "zap_get_history":
        raise ScanPolicyError("security_scoped_history_unavailable")
    if name == "zap_read_resource":
        uri = args.get("uri")
        if uri not in {"zap://scan-policies", "zap://report-templates", "zap://alerts"}:
            raise ScanPolicyError("security_scoped_history_unavailable")
        if uri == "zap://alerts":
            if not _scopes(client):
                raise ScanPolicyError("security_scope_required")
            basename = "zap-" + uuid.uuid4().hex + ".json"
            remote_root = os.environ.get("SUXIAOYOU_ZAP_REMOTE_REPORT_ROOT", "/scanner/reports")
            await _wait_passive(client)
            result_data(client, await client.call_tool("zap_generate_report", {
                "file_path": str(PurePosixPath(remote_root) / basename), "template": "traditional-json",
            }))
            report = scoped_zap_report(read_zap_report(basename), _scopes(client))
            return ToolResult(output=json.dumps(report, ensure_ascii=False))
    if name == "zap_list_resources":
        return ToolResult(output=json.dumps({"resources": ["zap://alerts", "zap://scan-policies", "zap://report-templates"]}))
    return ToolResult(output=json.dumps(result_data(client, await client.call_tool(name, args)), ensure_ascii=False))


async def _pen_tool(service, client, name: str, args: dict, ctx) -> ToolResult:
    _check_pen_args(name, args)
    scopes = []
    if name == "pentest_init":
        target = await approved_target(args["target_url"], _scopes(client))
        scopes = [target]
        args = {**args, "target_url": target, "scope": [target]}
    elif name not in _PEN_GLOBAL:
        binding = _owned_binding(service, client, str(args.get("session_id", "")), ctx.session_id)
        scopes = binding["scope_snapshot"]
        # A previously owned session still needs a fresh scope/DNS check when
        # reused. This does not claim to pin the vendor's subsequent DNS.
        for scope in scopes:
            await approved_target(scope, _scopes(client))
        await _validate_pen_urls(args, scopes)
    if name in _PEN_READ_ONLY:
        result = result_data(client, await client.call_tool(name, args))
        if not isinstance(result.get("data"), dict):
            raise ScanPolicyError("security_remote_contract_unknown")
        return ToolResult(output=json.dumps(result, ensure_ascii=False))
    job = _create_job(service, client, name, args, ctx, scopes)

    async def run(current):
        try:
            result = result_data(client, await client.call_tool(name, args))
        except ScanPolicyError:
            service.mark_unknown(current.id, connector_id=client.name, error_code="security_remote_tool_failed")
            return {"error_code": "security_remote_tool_failed"}
        data = result.get("data")
        if not isinstance(data, dict):
            service.mark_unknown(current.id, connector_id=client.name, error_code="security_remote_contract_unknown")
            return {"error_code": "security_remote_contract_unknown"}
        status = str(data.get("status", "")).strip().lower().replace("-", "_").replace(" ", "_")
        if status and status not in _PEN_SUCCESS:
            service.mark_unknown(current.id, connector_id=client.name, error_code="security_remote_status_unknown")
            return {"error_code": "security_remote_status_unknown"}
        if name == "pentest_init":
            external_id = data.get("session_id")
            if not isinstance(external_id, str) or not external_id:
                raise ScanPolicyError("security_scan_identity_missing")
            service.bind_remote_session(connector_id=client.name, external_id=external_id,
                                        session_id=ctx.session_id, scope_snapshot=scopes)
            service.set_external_id(current.id, connector_id=client.name, external_id=external_id)
        if name == "generate_report":
            content = data.get("content")
            format_name = data.get("format", args.get("format", "markdown"))
            if not isinstance(content, str) or format_name not in {"markdown", "json"}:
                raise ScanPolicyError("security_report_content_missing")
            artifact = import_inline_report(ctx.workspace, content, ".json" if format_name == "json" else ".md")
            await _deliver(ctx, artifact, client.tool_id(name))
            service.update_artifacts(current.id, connector_id=client.name, artifacts=[artifact])
            return {"text": "Report ready."}
        # The supported synchronous web tools return finding counts. Arbitrary
        # text/objects or an unknown new async contract are not completion proof.
        if name != "pentest_init" and not status and not any(
            type(data.get(key)) is int and data[key] >= 0 for key in ("new_findings", "total_findings")
        ):
            service.mark_unknown(current.id, connector_id=client.name, error_code="security_remote_contract_unknown")
            return {"error_code": "security_remote_contract_unknown"}
        return result

    service.start(job.id, connector_id=client.name, runner=run)
    return _job_result(service.get(job.id, connector_id=client.name))
