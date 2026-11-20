"""Server-owned contracts for the supported security MCP integrations.

Profiles never promote an external server to built-in trust. Credentials remain
in McpTokenStore; exported connector configuration contains no secrets.
"""
from __future__ import annotations

from copy import deepcopy
import ipaddress
import os
from urllib.parse import urlsplit, urlunsplit

ZAP_TOOLS = (
    "zap_version", "zap_info", "zap_create_context", "zap_start_spider",
    "zap_stop_spider", "zap_get_spider_status", "zap_start_ajax_spider",
    "zap_stop_ajax_spider", "zap_get_ajax_spider_status", "zap_start_active_scan",
    "zap_stop_active_scan", "zap_get_active_scan_status", "zap_get_passive_scan_status",
    "zap_generate_report", "zap_list_resources", "zap_read_resource",
)
PENCHEFF_TOOLS = (
    "pentest_init", "pentest_status", "pentest_configure",
    "recon_passive", "recon_api_discovery", "scan_injection",
    "scan_auth", "scan_authz", "scan_client_side", "scan_infrastructure", "scan_api",
    "scan_file_handling", "scan_business_logic", "scan_waf", "scan_advanced",
    "scan_websocket", "scan_oauth", "scan_dom_xss",
    "get_findings", "generate_report",
    "verify_finding", "list_scan_profiles", "calculate_cvss40", "check_dependencies",
)
_PROFILES = {
    "zap": {
        "id": "security-zap", "name": "ZAP", "url": "https://127.0.0.1:8282",
        "auth_mode": "raw_authorization",
        "credential_url": "https://www.zaproxy.org/docs/desktop/addons/mcp-integration/",
        "allowed_tool_patterns": list(ZAP_TOOLS),
        "approval_required_tool_patterns": ["*"],
    },
    "pencheff": {
        "id": "security-pencheff", "name": "Pencheff", "url": "https://mcp.pencheff.com/mcp",
        "auth_mode": "oauth_bearer",
        "credential_url": "https://docs.pencheff.com/features/mcp",
        "allowed_tool_patterns": list(PENCHEFF_TOOLS),
        "approval_required_tool_patterns": ["*"],
    },
}


class SecurityConfigurationError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def get_security_profile(integration: str) -> dict | None:
    if not integration:
        return None
    if integration not in _PROFILES:
        raise ValueError("Unsupported security integration")
    profile = deepcopy(_PROFILES[integration])
    if integration == "zap":
        profile["url"] = os.environ.get("SUXIAOYOU_ZAP_MCP_URL", profile["url"])
        if os.environ.get("SUXIAOYOU_ZAP_BROWSER_ENABLED") != "1":
            profile["allowed_tool_patterns"] = [name for name in profile["allowed_tool_patterns"] if "ajax_spider" not in name]
    return profile


def normalize_target(value: str) -> str:
    """Exact HTTP(S) origin and optional path boundary, without credentials."""
    if not isinstance(value, str) or len(value) > 2048 or any(ord(c) < 33 for c in value):
        raise ValueError("Invalid target URL")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Invalid target URL") from exc
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("Invalid target port")
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Targets must be HTTP(S) URLs without credentials")
    if parsed.query or parsed.fragment or "\\" in value or "%" in parsed.netloc:
        raise ValueError("Target scope cannot contain query, fragment or escaped authority")
    host = parsed.hostname.encode("idna").decode().lower().rstrip(".")
    if ":" in host:
        host = f"[{host}]"
    default = 443 if parsed.scheme == "https" else 80
    netloc = host + (f":{port}" if port and port != default else "")
    path = parsed.path.rstrip("/")
    if any(segment in {".", ".."} for segment in path.split("/")) or "%" in path:
        raise ValueError("Target scope cannot contain ambiguous path components")
    return urlunsplit((parsed.scheme, netloc, path, "", ""))


def validate_security_endpoint(integration: str, url: str) -> str:
    try:
        value = normalize_target(url)
    except ValueError as exc:
        raise SecurityConfigurationError("connector_endpoint_not_allowed") from exc
    if integration == "pencheff" and value != _PROFILES["pencheff"]["url"]:
        raise SecurityConfigurationError("connector_endpoint_not_allowed")
    if integration == "zap":
        if urlsplit(value).scheme != "https":
            raise SecurityConfigurationError("connector_endpoint_not_allowed")
        # Deployment operators may nominate scanner origins; browser/model
        # supplied connector fields cannot expand this server-owned boundary.
        configured = os.environ.get("SUXIAOYOU_ZAP_MCP_ALLOWED_URLS", "")
        permitted = [get_security_profile("zap")["url"]]
        permitted.extend(s.strip() for s in configured.split(",") if s.strip())
        if value not in {normalize_target(s) for s in permitted}:
            raise SecurityConfigurationError("connector_endpoint_not_allowed")
    return value


def validate_security_configuration(integration: str, **config) -> dict:
    profile = get_security_profile(integration)
    if profile is None:
        return config
    result = dict(config)
    result["url"] = validate_security_endpoint(integration, result.get("url", profile["url"]))
    transport = result.get("transport", "streamable_http")
    if transport != "streamable_http":
        raise ValueError("Security integrations use Streamable HTTP")
    result["transport"] = transport
    bounds = {"connection_timeout": (5,120), "tool_timeout": (10,300),
              "max_concurrent_jobs": (1,4), "max_job_seconds": (30,7200), "max_jobs_per_day": (1,100)}
    for key, (low, high) in bounds.items():
        if key in result and (type(result[key]) is not int or not low <= result[key] <= high):
            raise ValueError(f"{key} must be between {low} and {high}")
    targets = result.get("allowed_targets", [])
    if not isinstance(targets, list) or len(targets) > 50:
        raise SecurityConfigurationError("connector_targets_invalid")
    try:
        result["allowed_targets"] = list(dict.fromkeys(normalize_target(item) for item in targets))
    except (ValueError, UnicodeError) as exc:
        raise SecurityConfigurationError("connector_targets_invalid") from exc
    return result


def target_in_scope(target: str, scopes: list[str]) -> bool:
    actual = normalize_target(target.split("?",1)[0].split("#",1)[0])
    return any(actual == scope or actual.startswith(scope + "/") for scope in scopes)


def private_target_allowed(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    if ip.is_global:
        return True
    approved = os.environ.get("SUXIAOYOU_SECURITY_TARGET_CIDRS", "")
    return any(ip in ipaddress.ip_network(item.strip(), strict=False)
               for item in approved.split(",") if item.strip())
