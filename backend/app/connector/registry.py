"""ConnectorRegistry — manages deduplicated MCP server connections.

Wraps McpManager (composition) and adds:
- Deduplication by URL for remote servers, by name for local
- Independent enable/disable per connector
- Custom connector CRUD
- Persistence of user state (enabled set + custom connectors)
"""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from app.auth.credential_store import CredentialStoreError
from app.connector.model import (
    CONNECTOR_PROVENANCE_CUSTOM,
    REMOTE_AUTH_OAUTH_BEARER,
    SUPPORTED_CONNECTOR_PROVENANCE,
    SUPPORTED_REMOTE_AUTH_MODES,
    ConnectorInfo,
)
from app.mcp.manager import McpManager
from app.mcp.local_approval import LocalMcpApprovalResult
from app.mcp.tool_wrapper import McpToolWrapper
from app.tool.base import ToolDefinition
from app.utils.atomic_write import atomic_write_text

logger = logging.getLogger(__name__)


class ConnectorPersistenceError(RuntimeError):
    """A connector state transition could not be durably persisted."""


def _external_runtime_stopped() -> bool:
    try:
        from app.security.control import get_security_control

        return get_security_control().emergency_stop
    except RuntimeError:
        return False


@asynccontextmanager
async def _external_runtime_transition(*, already_owned: bool = False):
    """Serialize all starts against the emergency-stop state transition."""

    if already_owned:
        yield
        return
    try:
        from app.security.control import get_security_control

        control = get_security_control()
    except RuntimeError:
        yield
        return
    async with control.transition_lock:
        yield


class ConnectorRegistry:
    """Single source of truth for all MCP connector state."""

    def __init__(self, project_dir: str | None = None) -> None:
        self._connectors: dict[str, ConnectorInfo] = {}
        self._mcp_manager: McpManager | None = None
        self._tool_registry: Any | None = None  # set via set_tool_registry()
        self._project_dir = project_dir
        # Direct Google OAuth writes credentials outside McpTokenStore and then
        # restarts the local MCP process.  Keep its callback/disconnect runtime
        # transitions ordered on this registry instance so a stale callback
        # cannot tear down a newer authorization.
        self._google_auth_operation_lock = asyncio.Lock()
        self._state_operation_lock = asyncio.Lock()

        # Persistence paths
        if project_dir:
            self._state_path = Path(project_dir).resolve() / ".suxiaoyou" / "connectors.json"
        else:
            self._state_path = Path.home() / ".suxiaoyou" / "connectors.json"

        self._persisted_state = self._load_state()

        # Load static catalog (enriched metadata for known connectors)
        self._catalog = self._load_catalog()

    # ------------------------------------------------------------------
    # Registration (called during startup)
    # ------------------------------------------------------------------

    def register_from_plugin(
        self,
        plugin_name: str,
        mcp_servers: dict[str, dict[str, Any]],
        *,
        source: str = CONNECTOR_PROVENANCE_CUSTOM,
    ) -> list[str]:
        """Extract unique connectors from a plugin's MCP config.

        Deduplicates remote servers by URL, local servers by name.
        Returns the list of connector IDs this plugin references.
        """
        connector_ids: list[str] = []
        # Only bundled plugins are trusted as built-ins.  Any absent or
        # malformed provenance is conservatively treated as user supplied.
        connector_provenance = (
            source
            if isinstance(source, str)
            and source in SUPPORTED_CONNECTOR_PROVENANCE
            else CONNECTOR_PROVENANCE_CUSTOM
        )

        for raw_key, config in mcp_servers.items():
            if not isinstance(config, dict):
                continue

            # Strip plugin namespace if present (e.g. "engineering:slack" → "slack")
            if ":" in raw_key:
                connector_id = raw_key.split(":", 1)[1]
            else:
                connector_id = raw_key

            url = config.get("url", "")
            server_type = config.get("type", "remote")

            # Skip entries with no URL for remote servers
            if server_type == "remote" and not url:
                continue

            # Check if this connector already exists (dedup)
            existing = self._find_by_url(url) if url else self._connectors.get(connector_id)

            if existing:
                # Add plugin reference if not already there
                if plugin_name not in existing.referenced_by:
                    existing.referenced_by.append(plugin_name)
                connector_ids.append(existing.id)
                continue

            # Create new connector, enriched with catalog metadata
            catalog_entry = self._catalog.get(connector_id, {})
            auth_mode = catalog_entry.get("auth_mode", REMOTE_AUTH_OAUTH_BEARER)
            if auth_mode not in SUPPORTED_REMOTE_AUTH_MODES:
                # Catalog data ships with the application, but still fail
                # closed if it is malformed instead of turning it into a
                # generic header injection mechanism.
                logger.warning(
                    "Connector '%s' has unsupported auth mode %r; using OAuth bearer",
                    connector_id,
                    auth_mode,
                )
                auth_mode = REMOTE_AUTH_OAUTH_BEARER

            allowed_tool_patterns = self._catalog_patterns(
                catalog_entry,
                "allowed_tool_patterns",
            )
            approval_required_tool_patterns = self._catalog_patterns(
                catalog_entry,
                "approval_required_tool_patterns",
            )

            connector = ConnectorInfo(
                id=connector_id,
                name=catalog_entry.get("name", connector_id.replace("-", " ").title()),
                url=url,
                type=server_type,
                description=catalog_entry.get(
                    "description",
                    f"{connector_id.replace('-', ' ').title()} integration",
                ),
                category=catalog_entry.get("category", "other"),
                enabled=connector_id in self._persisted_state.get("enabled", []),
                source=connector_provenance,
                local_config=(
                    {
                        k: v
                        for k, v in config.items()
                        if k not in ("type", "url", "enabled")
                    }
                    if server_type == "local"
                    else {}
                ),
                referenced_by=[plugin_name],
                auth_mode=auth_mode,
                credential_url=str(catalog_entry.get("credential_url", "")),
                allowed_tool_patterns=allowed_tool_patterns,
                approval_required_tool_patterns=approval_required_tool_patterns,
            )

            self._connectors[connector_id] = connector
            connector_ids.append(connector_id)

        return connector_ids

    def register_custom(
        self,
        id: str,
        name: str,
        url: str,
        description: str = "",
        category: str = "custom",
        *,
        integration: str = "",
        transport: str = "auto",
        connection_timeout: int = 30,
        tool_timeout: int = 300,
        allowed_targets: list[str] | None = None,
        max_concurrent_jobs: int = 1,
        max_job_seconds: int = 1800,
        max_jobs_per_day: int = 20,
    ) -> ConnectorInfo:
        """Persist a user connector, then publish its disabled runtime config."""
        if id in self._connectors:
            raise ValueError(f"Connector '{id}' already exists")

        connector = ConnectorInfo(
            id=id,
            name=name,
            url=url,
            type="remote",
            description=description or f"{name} (custom connector)",
            category=category,
            enabled=False,
            source=CONNECTOR_PROVENANCE_CUSTOM,
            integration=integration,
            transport=transport,
            connection_timeout=connection_timeout,
            tool_timeout=tool_timeout,
            allowed_targets=list(allowed_targets or []),
            max_concurrent_jobs=max_concurrent_jobs,
            max_job_seconds=max_job_seconds,
            max_jobs_per_day=max_jobs_per_day,
        )
        self._apply_security_profile(connector)
        desired = deepcopy(self._persisted_state)
        desired.setdefault("custom", []).append(self._custom_state(connector))
        self._persist_state(desired)
        self._persisted_state = desired
        self._connectors[id] = connector
        if self._mcp_manager is not None:
            self._mcp_manager.add_config(id, self._manager_config(connector))
        return connector

    async def update_custom(
        self,
        id: str,
        *,
        name: str | None = None,
        url: str | None = None,
        description: str | None = None,
        category: str | None = None,
        transport: str | None = None,
        connection_timeout: int | None = None,
        tool_timeout: int | None = None,
        allowed_targets: list[str] | None = None,
        max_concurrent_jobs: int | None = None,
        max_job_seconds: int | None = None,
        max_jobs_per_day: int | None = None,
    ) -> ConnectorInfo | None:
        """Edit a custom connector without a restart or credential reuse by URL."""
        async with _external_runtime_transition():
            async with self._state_operation_lock:
                connector = self._connectors.get(id)
                if connector is None or connector.source != CONNECTOR_PROVENANCE_CUSTOM:
                    return None
                changes = {
                    key: value for key, value in {
                        "name": name,
                        "url": url,
                        "description": description,
                        "category": category,
                        "transport": transport,
                        "connection_timeout": connection_timeout,
                        "tool_timeout": tool_timeout,
                        "allowed_targets": list(allowed_targets) if allowed_targets is not None else None,
                        "max_concurrent_jobs": max_concurrent_jobs,
                        "max_job_seconds": max_job_seconds,
                        "max_jobs_per_day": max_jobs_per_day,
                    }.items() if value is not None
                }
                updated = replace(connector, **changes)
                self._apply_security_profile(updated)
                desired = deepcopy(self._persisted_state)
                customs = [item for item in desired.get("custom", []) if item.get("id") != id]
                customs.append(self._custom_state(updated))
                desired["custom"] = customs
                # Do not close a healthy connection or mutate its auth until
                # the durable state write has succeeded.
                self._persist_state(desired)
                self._persisted_state = desired
                self._connectors[id] = updated
                if self._mcp_manager is not None:
                    config = self._manager_config(updated)
                    if self._mcp_manager._config.get(id) != config:
                        try:
                            await self._mcp_manager.update_config(
                                id, config, clear_credentials=connector.url != updated.url,
                            )
                        except CredentialStoreError:
                            self._restore_custom_state(connector)
                            self._connectors[id] = connector
                            raise
                        except Exception:
                            logger.exception("Failed to connect updated connector '%s'", id)
                    self.sync_tools()
                return updated

    async def remove_custom(self, id: str) -> bool:
        """Persist removal, then close the live client and discard its credentials."""
        async with self._state_operation_lock:
            connector = self._connectors.get(id)
            if not connector or connector.source != CONNECTOR_PROVENANCE_CUSTOM:
                return False
            desired = deepcopy(self._persisted_state)
            desired["custom"] = [c for c in desired.get("custom", []) if c.get("id") != id]
            desired["enabled"] = [cid for cid in desired.get("enabled", []) if cid != id]
            self._persist_state(desired)
            self._persisted_state = desired
            if self._mcp_manager is not None:
                try:
                    await self._mcp_manager.remove_config(id)
                except CredentialStoreError:
                    self._restore_custom_state(connector)
                    raise
            del self._connectors[id]
            self.sync_tools()
            return True

    def _restore_custom_state(self, connector: ConnectorInfo) -> None:
        """Roll back one failed credential transition without losing new IDs."""
        desired = deepcopy(self._persisted_state)
        desired["custom"] = [
            item for item in desired.get("custom", []) if item.get("id") != connector.id
        ] + [self._custom_state(connector)]
        if connector.enabled and connector.id not in desired.setdefault("enabled", []):
            desired["enabled"].append(connector.id)
        self._persist_state(desired)
        self._persisted_state = desired

    @staticmethod
    def _custom_state(connector: ConnectorInfo) -> dict[str, Any]:
        # Trust/provenance, tool approval patterns, and secrets are never
        # restored from user-controlled JSON. Security profiles are reapplied
        # from the server-owned catalog on every load and edit.
        return {
            key: deepcopy(getattr(connector, key))
            for key in (
                "id", "name", "url", "description", "category", "integration",
                "transport", "connection_timeout", "tool_timeout", "allowed_targets",
                "max_concurrent_jobs", "max_job_seconds", "max_jobs_per_day",
            )
        }

    @staticmethod
    def _apply_security_profile(connector: ConnectorInfo) -> None:
        """Apply server-owned constraints for supported security integrations."""
        from app.connector.security_integrations import (
            get_security_profile,
            validate_security_configuration,
        )

        profile = get_security_profile(connector.integration)
        if profile is None:
            return
        if connector.id != profile["id"]:
            raise ValueError("Security integration requires its assigned connector ID")
        values = {
            key: deepcopy(getattr(connector, key))
            for key in (
                "url", "transport", "connection_timeout", "tool_timeout", "allowed_targets",
                "max_concurrent_jobs", "max_job_seconds", "max_jobs_per_day",
            )
        }
        if values["transport"] == "auto":
            values["transport"] = "streamable_http"
        validated = validate_security_configuration(connector.integration, **values)
        for key, value in validated.items():
            setattr(connector, key, value)
        connector.auth_mode = profile["auth_mode"]
        connector.credential_url = profile["credential_url"]
        connector.allowed_tool_patterns = list(profile["allowed_tool_patterns"])
        connector.approval_required_tool_patterns = list(
            profile["approval_required_tool_patterns"]
        )

    @staticmethod
    def _manager_config(connector: ConnectorInfo) -> dict[str, Any]:
        if connector.type == "local":
            return {
                "type": "local", "enabled": connector.enabled,
                **connector.local_config,
                "connector_provenance": connector.source,
            }
        return {
            "type": "remote",
            "url": connector.url,
            "enabled": connector.enabled,
            "auth_mode": connector.auth_mode,
            "allowed_tool_patterns": list(connector.allowed_tool_patterns),
            "approval_required_tool_patterns": list(connector.approval_required_tool_patterns),
            "connector_provenance": connector.source,
            "integration": connector.integration,
            "transport": connector.transport,
            "timeout": connector.connection_timeout,
            "tool_timeout": connector.tool_timeout,
            "allowed_targets": list(connector.allowed_targets),
            "max_concurrent_jobs": connector.max_concurrent_jobs,
            "max_job_seconds": connector.max_job_seconds,
            "max_jobs_per_day": connector.max_jobs_per_day,
        }

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def prepare(self) -> None:
        """Build local connector state without opening network/process connections."""
        if self._mcp_manager is not None:
            return

        # Restore custom connectors from persisted state
        for custom in self._persisted_state.get("custom", []):
            cid = custom.get("id", "")
            if cid and cid not in self._connectors:
                restored = ConnectorInfo(
                    id=cid,
                    name=custom.get("name", cid),
                    url=custom.get("url", ""),
                    type="remote",
                    description=custom.get("description", ""),
                    category=custom.get("category", "custom"),
                    enabled=cid in self._persisted_state.get("enabled", []),
                    source=CONNECTOR_PROVENANCE_CUSTOM,
                    integration=custom.get("integration", ""),
                    transport=custom.get("transport", "auto"),
                    connection_timeout=custom.get("connection_timeout", 30),
                    tool_timeout=custom.get("tool_timeout", 300),
                    allowed_targets=list(custom.get("allowed_targets", [])),
                    max_concurrent_jobs=custom.get("max_concurrent_jobs", 1),
                    max_job_seconds=custom.get("max_job_seconds", 1800),
                    max_jobs_per_day=custom.get("max_jobs_per_day", 20),
                )
                try:
                    self._apply_security_profile(restored)
                except ValueError:
                    logger.warning("Skipping invalid persisted security connector '%s'", cid)
                    continue
                self._connectors[cid] = restored

        # Inject credentials into local connectors that need them
        # Preparing the registry is part of the readiness-critical startup
        # path. Keep protected Google values opaque here; enabled connectors
        # hydrate them only in the post-yield connection task below.
        self._inject_local_credentials(resolve_secrets=False)

        # Build MCP config dict from all connectors (enabled or not)
        mcp_config = {
            cid: self._manager_config(connector)
            for cid, connector in self._connectors.items()
        }

        self._mcp_manager = McpManager(
            mcp_config,
            project_dir=self._project_dir,
            start_allowed=lambda: not _external_runtime_stopped(),
        )

        logger.info(
            "ConnectorRegistry prepared: %d connectors (%d enabled)",
            len(self._connectors),
            sum(1 for c in self._connectors.values() if c.enabled),
        )

    async def connect_enabled(self, *, transition_owned: bool = False) -> None:
        """Connect enabled servers, then publish their discovered tools."""
        async with _external_runtime_transition(already_owned=transition_owned):
            if _external_runtime_stopped():
                self.sync_tools()
                return
            if self._mcp_manager is None:
                self.prepare()
            if self._mcp_manager is None:  # pragma: no cover - defensive invariant
                return
            await asyncio.to_thread(
                self._inject_local_credentials,
                resolve_secrets=True,
            )
            await self._mcp_manager.startup()
            self.sync_tools()

    async def startup(self) -> None:
        """Backward-compatible combined prepare/connect lifecycle."""
        self.prepare()
        await self.connect_enabled()

    async def shutdown(self) -> None:
        """Disconnect all MCP servers."""
        if self._mcp_manager:
            await self._mcp_manager.shutdown()

    # ------------------------------------------------------------------
    # CRUD / state
    # ------------------------------------------------------------------

    def list_connectors(self) -> list[ConnectorInfo]:
        """Return all connectors sorted by name."""
        return sorted(self._connectors.values(), key=lambda c: c.name)

    def get(self, id: str) -> ConnectorInfo | None:
        """Get a single connector by ID."""
        return self._connectors.get(id)

    async def enable(self, id: str) -> bool:
        """Enable a connector and attempt to connect it."""
        if id == "google-workspace":
            async with self._google_auth_operation_lock:
                await asyncio.to_thread(self._inject_local_credentials)
                return await self._enable_unlocked(id)
        return await self._enable_unlocked(id)

    async def _enable_unlocked(self, id: str) -> bool:
        async with _external_runtime_transition():
            async with self._state_operation_lock:
                connector = self._connectors.get(id)
                if not connector or connector.enabled:
                    return False

                desired = deepcopy(self._persisted_state)
                enabled = desired.setdefault("enabled", [])
                if id not in enabled:
                    enabled.append(id)
                self._persist_state(desired)
                self._persisted_state = desired
                connector.enabled = True
                logger.info("Connector enabled: %s", id)
                if self._mcp_manager:
                    config = self._mcp_manager._config.get(id)
                    if isinstance(config, dict):
                        config["enabled"] = True

                # Actually connect the MCP server only while the same transition
                # lock still protects the emergency-stop decision.
                if self._mcp_manager and not _external_runtime_stopped():
                    try:
                        await self._mcp_manager.reconnect(id)
                    except Exception as e:
                        logger.warning("Failed to connect '%s' after enable: %s", id, e)
                    self.sync_tools()

                return True

    async def disable(self, id: str) -> bool:
        """Disable a connector and disconnect it."""
        if id == "google-workspace":
            from app.api.google_auth import fence_google_auth_disconnect

            # Disabling must also cancel a direct OAuth callback already in
            # flight; otherwise it could persist tokens and reconnect the
            # runtime immediately after the user disabled the connector.
            fence_google_auth_disconnect(self._project_dir)
            async with self._google_auth_operation_lock:
                return await self._disable_unlocked(id)
        return await self._disable_unlocked(id)

    async def _disable_unlocked(self, id: str) -> bool:
        async with self._state_operation_lock:
            connector = self._connectors.get(id)
            if not connector or not connector.enabled:
                return False

            desired = deepcopy(self._persisted_state)
            desired["enabled"] = [
                connector_id
                for connector_id in desired.get("enabled", [])
                if connector_id != id
            ]
            self._persist_state(desired)
            self._persisted_state = desired
            connector.enabled = False
            logger.info("Connector disabled: %s", id)

            # Disconnect the MCP server
            if self._mcp_manager:
                config = self._mcp_manager._config.get(id)
                if isinstance(config, dict):
                    config["enabled"] = False
                try:
                    await self._mcp_manager.disable(id)
                except Exception as e:
                    logger.warning("Failed to disconnect '%s' after disable: %s", id, e)
                self.sync_tools()

            return True

    async def connect(self, id: str, redirect_uri: str) -> dict[str, str] | None:
        """Start OAuth flow for a connector. Returns auth URL info or None."""
        async with _external_runtime_transition():
            if _external_runtime_stopped():
                return None
            # Google Workspace uses /api/google/auth-start and a generation-fenced
            # direct OAuth state machine. Never create a second generic MCP OAuth
            # flow for the same local runtime.
            if id == "google-workspace":
                return None
            if not self._mcp_manager:
                return None
            return await self._mcp_manager.start_auth(id, redirect_uri)

    async def complete_auth(self, state: str, code: str) -> bool:
        """Complete OAuth flow with auth code."""
        async with _external_runtime_transition():
            if _external_runtime_stopped():
                return False
            if not self._mcp_manager:
                return False
            result = await self._mcp_manager.complete_auth(state, code)
            if result:
                self.sync_tools()
            return result

    async def disconnect(self, id: str) -> bool:
        """Revoke OAuth tokens and disconnect."""
        if id == "google-workspace":
            from app.api.google_auth import (
                delete_google_tokens,
                fence_google_auth_disconnect,
            )

            # Fence before the first await. Callback commits for this workspace
            # cannot pass their generation CAS while this operation waits.
            fence_google_auth_disconnect(self._project_dir)
            async with self._google_auth_operation_lock:
                result = await self._disconnect_unlocked(id)
                if result:
                    delete_google_tokens(self._project_dir)
                    await asyncio.to_thread(self._inject_local_credentials)
                return result
        return await self._disconnect_unlocked(id)

    async def _disconnect_unlocked(self, id: str) -> bool:
        async with self._state_operation_lock:
            if not self._mcp_manager:
                return False
            result = await self._mcp_manager.disconnect_auth(id)
            self.sync_tools()
            return result

    async def reconnect(self, id: str) -> bool:
        """Reconnect a specific connector."""
        if id == "google-workspace":
            async with self._google_auth_operation_lock:
                await asyncio.to_thread(self._inject_local_credentials)
                return await self._reconnect_unlocked(id)
        return await self._reconnect_unlocked(id)

    async def approve_local_startup(
        self,
        id: str,
        fingerprint: str,
    ) -> LocalMcpApprovalResult:
        """Approve one exact local launch and immediately attempt connection."""

        async with _external_runtime_transition():
            connector = self._connectors.get(id)
            if (
                connector is None
                or connector.type != "local"
                or not connector.enabled
                or self._mcp_manager is None
                or _external_runtime_stopped()
            ):
                return LocalMcpApprovalResult(
                    approval_persisted=False,
                    connected=False,
                    status="blocked",
                    error="Connector is not eligible for local startup approval",
                )
            approved = await self._mcp_manager.approve_local_startup(id, fingerprint)
            self.sync_tools()
            return approved

    async def _reconnect_unlocked(self, id: str) -> bool:
        async with _external_runtime_transition():
            async with self._state_operation_lock:
                connector = self._connectors.get(id)
                if (
                    _external_runtime_stopped()
                    or connector is None
                    or not connector.enabled
                    or not self._mcp_manager
                ):
                    return False
                result = await self._mcp_manager.reconnect(id)
                self.sync_tools()
                return result

    async def reconnect_google_runtime_locked(self) -> bool:
        """Reconnect Google while its direct-OAuth operation lock is held."""

        if not self._google_auth_operation_lock.locked():
            raise RuntimeError("Google OAuth operation lock is not held")
        return await self._reconnect_unlocked("google-workspace")

    async def disconnect_google_runtime_locked(self) -> bool:
        """Close Google runtime only; direct-token cleanup is caller-owned."""

        if not self._google_auth_operation_lock.locked():
            raise RuntimeError("Google OAuth operation lock is not held")
        return await self._disconnect_unlocked("google-workspace")

    # ------------------------------------------------------------------
    # Tool registry integration
    # ------------------------------------------------------------------

    def set_tool_registry(self, registry: Any) -> None:
        """Bind a ToolRegistry so MCP tool changes are synced automatically."""
        self._tool_registry = registry

    def sync_tools(self) -> None:
        """Synchronise MCP tools in the ToolRegistry with current connections.

        Removes stale MCP tools and adds newly available ones.
        Called automatically after enable/disable/connect/disconnect.
        """
        if not self._tool_registry:
            return

        # Remove all existing MCP tools (they start with a connector id prefix)
        existing_ids = [
            tid for tid, tool in list(self._tool_registry._tools.items())
            if isinstance(tool, McpToolWrapper)
        ]
        for tid in existing_ids:
            self._tool_registry.unregister(tid)

        # Re-add tools from currently connected servers
        mcp_tools = self.tools()
        for tool in mcp_tools:
            self._tool_registry.register(tool)

        # Register/unregister ToolSearchTool based on MCP tool availability
        from app.tool.builtin.tool_search import ToolSearchTool

        has_search = self._tool_registry.get("tool_search") is not None
        if mcp_tools and not has_search:
            self._tool_registry.register(ToolSearchTool(self._tool_registry))
        elif not mcp_tools and has_search:
            self._tool_registry.unregister("tool_search")

        logger.info(
            "MCP tools synced: %d tools from connected servers",
            len(mcp_tools),
        )

    # ------------------------------------------------------------------
    # Tool / status access (delegates to McpManager)
    # ------------------------------------------------------------------

    def tools(self) -> list[ToolDefinition]:
        """Get all tools from connected MCP servers."""
        if not self._mcp_manager:
            return []
        return self._mcp_manager.tools()

    def status(self) -> dict[str, dict[str, Any]]:
        """Return connection status of all connectors.

        Merges McpManager runtime status with ConnectorInfo metadata.
        """
        mcp_status = self._mcp_manager.status() if self._mcp_manager else {}

        result: dict[str, dict[str, Any]] = {}
        for cid, connector in self._connectors.items():
            runtime = mcp_status.get(cid, {})
            mcp_connected = runtime.get("status") == "connected"
            effective_status = runtime.get("status", "disabled" if not connector.enabled else "disconnected")

            local_approval = None
            if self._mcp_manager is not None and connector.type == "local":
                candidate = self._mcp_manager.local_startup_approval(cid)
                if isinstance(candidate, dict):
                    local_approval = candidate
                    if connector.enabled and candidate.get("required"):
                        effective_status = "needs_approval"
                        mcp_connected = False

            # Google Workspace: MCP server can start without OAuth tokens.
            # Run direct OAuth before local-process approval so the one approval
            # presented after callback covers the exact credential environment.
            if cid == "google-workspace" and connector.enabled:
                from app.api.google_auth import load_google_tokens
                tokens = load_google_tokens(self._project_dir)
                if not tokens or not tokens.get("refresh_token"):
                    mcp_connected = False
                    effective_status = "needs_auth"

            result[cid] = {
                **connector.to_dict(),
                "connected": mcp_connected,
                "status": effective_status,
                "error": runtime.get("error"),
                "tools_count": runtime.get("tools", 0),
                "credential_configured": (
                    self._mcp_manager.has_stored_token(cid)
                    if self._mcp_manager and connector.type != "local"
                    else False
                ),
                "local_approval": local_approval,
            }

        return result

    @property
    def mcp_manager(self) -> McpManager | None:
        """Access the underlying McpManager (for backward compatibility)."""
        return self._mcp_manager

    @property
    def google_auth_operation_lock(self) -> asyncio.Lock:
        """Serialize direct Google OAuth runtime transitions."""

        return self._google_auth_operation_lock

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _inject_local_credentials(self, *, resolve_secrets: bool = True) -> None:
        """Inject stored credentials into local connectors as environment vars.

        google-workspace-mcp expects:
          GOOGLE_WORKSPACE_CLIENT_ID
          GOOGLE_WORKSPACE_CLIENT_SECRET
          GOOGLE_WORKSPACE_REFRESH_TOKEN
        """
        gw = self._connectors.get("google-workspace")
        if not gw or gw.type != "local":
            return

        try:
            from app.config import get_settings
            settings = get_settings()
            client_id = settings.google_client_id
            client_secret = settings.google_client_secret
            if resolve_secrets:
                from app.auth.credential_store import resolve_env_value

                client_secret = resolve_env_value(
                    "SUXIAOYOU_GOOGLE_CLIENT_SECRET",
                    client_secret,
                )
        except Exception:
            return

        if not client_id:
            return

        from app.api.google_auth import load_google_tokens
        tokens = load_google_tokens(self._project_dir)

        env = gw.local_config.setdefault("environment", {})
        env["GOOGLE_WORKSPACE_CLIENT_ID"] = client_id
        if resolve_secrets:
            env["GOOGLE_WORKSPACE_CLIENT_SECRET"] = client_secret
        else:
            # Never hand an opaque reference to a child process as though it
            # were a usable secret. The shared config dict is populated by the
            # post-readiness connection path before an enabled connector runs.
            env.pop("GOOGLE_WORKSPACE_CLIENT_SECRET", None)

        if tokens and tokens.get("refresh_token"):
            env["GOOGLE_WORKSPACE_REFRESH_TOKEN"] = tokens["refresh_token"]
        else:
            env.pop("GOOGLE_WORKSPACE_REFRESH_TOKEN", None)

    def _find_by_url(self, url: str) -> ConnectorInfo | None:
        """Find a connector by URL (for dedup)."""
        if not url:
            return None
        normalized = self._normalize_url(url)
        for connector in self._connectors.values():
            if self._normalize_url(connector.url) == normalized:
                return connector
        return None

    @staticmethod
    def _normalize_url(url: str) -> str:
        """Normalize URL for deduplication comparison."""
        parsed = urlparse(url)
        # Strip trailing slashes, lowercase host
        path = parsed.path.rstrip("/")
        return f"{parsed.scheme}://{parsed.netloc.lower()}{path}"

    def _load_catalog(self) -> dict[str, dict[str, Any]]:
        """Load the static connector catalog with enriched metadata."""
        catalog_path = Path(__file__).parent.parent / "data" / "connectors.json"
        if not catalog_path.is_file():
            return {}
        try:
            data = json.loads(catalog_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError) as e:
            logger.warning("Cannot read connector catalog: %s", e)
            return {}

    @staticmethod
    def _catalog_patterns(entry: dict[str, Any], key: str) -> list[str]:
        """Return a small, validated list of trusted tool-name patterns."""

        raw = entry.get(key, [])
        if not isinstance(raw, list):
            return []
        patterns: list[str] = []
        for item in raw:
            if not isinstance(item, str):
                continue
            pattern = item.strip()
            if pattern and len(pattern) <= 160:
                patterns.append(pattern)
        return patterns

    def _load_state(self) -> dict[str, Any]:
        """Load persisted user state (enabled set + custom connectors)."""
        if not self._state_path.is_file():
            return {"enabled": [], "custom": []}
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, json.JSONDecodeError) as e:
            logger.warning("Cannot read connector state: %s", e)
        return {"enabled": [], "custom": []}

    def _persist_state(self, state: dict[str, Any] | None = None) -> None:
        """Save user state to disk."""
        desired = self._persisted_state if state is None else state
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(
                self._state_path,
                json.dumps(desired, indent=2),
                encoding="utf-8",
            )
        except OSError as exc:
            logger.error("Cannot persist connector state: %s", exc)
            raise ConnectorPersistenceError(
                "Connector state could not be saved; no runtime change was applied"
            ) from exc
