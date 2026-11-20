"""Private per-tenant ZAP sidecars; no published ports or shared scanner state."""
from __future__ import annotations

from contextlib import suppress
import hashlib
import json

OWNER = "io.suxiaoyou.cloud.owner"
GENERATION = "io.suxiaoyou.cloud.generation"
COMPONENT = "io.suxiaoyou.cloud.component"
PARENT = "io.suxiaoyou.cloud.runtime"
RUNTIME_MOUNT = "/tenant-zap"
ZAP_ENV = {
    "SUXIAOYOU_ZAP_MCP_URL": "https://127.0.0.1:8282",
    "SUXIAOYOU_SECURITY_MCP_CA_BUNDLE": "/tenant-zap/ca.pem",
    "SUXIAOYOU_ZAP_MCP_KEY_FILE": "/tenant-zap/mcp.key",
    "SUXIAOYOU_ZAP_REPORT_ROOT": "/tenant-zap/reports",
    "SUXIAOYOU_ZAP_REMOTE_REPORT_ROOT": "/scanner/reports",
}


def names(user_id: str) -> tuple[str, str, str]:
    owner = hashlib.sha256(user_id.encode()).hexdigest()
    return owner, f"sxy-zap-{owner[:32]}", f"sxy-zap-data-{owner[:32]}"


def runtime_has_zap(info: dict | None) -> bool:
    return bool(info and any(mount.get("Destination") == RUNTIME_MOUNT
                            for mount in info.get("Mounts", [])))


def unavailable(message: str):
    # Imported at call time because RuntimeSupervisor includes this mixin.
    from app.cloud.runtime import RuntimeUnavailable
    return RuntimeUnavailable(message)


class TenantZapRuntime:
    """Uses the supervisor's Docker transport and owning tenant record only."""

    def _zap_error(self, record, message: str | None = None) -> str:
        if not hasattr(self, "_zap_failures"):
            self._zap_failures = {}
        key = (record.user_id, record.generation)
        if message is not None:
            self._zap_failures[key] = message
        return self._zap_failures.get(key, "")

    def _zap_resources(self) -> list[str]:
        return ["--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges:true",
                "--user", "10001:10001", "--memory", self.settings.runtime_zap_memory,
                "--cpus", str(self.settings.runtime_zap_cpus),
                "--pids-limit", str(self.settings.runtime_zap_pids),
                "--tmpfs", "/tmp:rw,nosuid,nodev,size=256m,mode=1777"]

    async def _prepare_zap(self, record) -> str:
        owner, _, volume = names(record.user_id)
        output = await self._docker("volume", "inspect", volume, missing_ok=True)
        if output:
            try:
                labels = json.loads(output)[0].get("Labels") or {}
                if labels.get(OWNER) != owner or labels.get(COMPONENT) != "zap":
                    raise unavailable("ZAP 存储归属校验失败")
            except (KeyError, ValueError, IndexError, TypeError):
                raise unavailable("ZAP 存储状态无效") from None
        else:
            await self._docker("volume", "create", "--label", f"{OWNER}={owner}",
                               "--label", f"{COMPONENT}=zap", volume)
        # Copy the image's UID 10001 /scanner directory into a new empty volume
        # before the engine first mounts it read-only. Never pull at startup.
        await self._docker("run", "--rm", "--pull=never", "--network", "none",
            "--label", f"{OWNER}={owner}", "--label", f"{COMPONENT}=zap-init",
            *self._zap_resources(), "--mount", f"type=volume,source={volume},target=/scanner",
            "--entrypoint", "python3", self.settings.runtime_zap_image, "-c",
            "import os,pathlib; p=pathlib.Path('/scanner'); "
            "assert not p.is_symlink() and p.stat().st_uid==os.getuid(); "
            "p.chmod(0o700); "
            "[(p/n).mkdir(mode=0o700,exist_ok=True) for n in ('home','reports')]",
            timeout=self.settings.runtime_zap_start_timeout)
        return volume

    async def _inspect_zap(self, record) -> dict | None:
        owner, name, _ = names(record.user_id)
        output = await self._docker("container", "inspect", name, missing_ok=True)
        if output is None:
            return None
        try:
            info = json.loads(output)[0]
            labels = info["Config"]["Labels"] or {}
            if (labels.get(OWNER) != owner or labels.get(COMPONENT) != "zap"
                    or labels.get(GENERATION) != str(record.generation)
                    or labels.get(PARENT) != record.container_name):
                raise unavailable("ZAP 运行实例归属或代次校验失败")
            allowed_networks = {f"container:{record.container_name}"}
            if record.container_id:
                allowed_networks.add(f"container:{record.container_id}")
            if info.get("HostConfig", {}).get("NetworkMode") not in allowed_networks:
                raise unavailable("ZAP 运行网络归属校验失败")
            return info
        except (KeyError, ValueError, IndexError, TypeError):
            raise unavailable("ZAP 运行实例状态无效") from None

    async def _stop_zap(self, record, runtime_info: dict | None = None) -> None:
        if not self.settings.runtime_zap_enabled and not runtime_has_zap(runtime_info):
            return
        info = await self._inspect_zap(record)
        if info is not None:
            _, name, _ = names(record.user_id)
            if info.get("State", {}).get("Running"):
                await self._docker("stop", "--time", "20", name, timeout=30)
            await self._docker("rm", "--force", name)

    async def _start_zap(self, record) -> None:
        owner, name, volume = names(record.user_id)
        existing = await self._inspect_zap(record)
        if existing:
            health = existing.get("State", {}).get("Health", {}).get("Status")
            if existing.get("State", {}).get("Running") and health in {"healthy", "starting"}:
                return
            await self._stop_zap(record)
        await self._docker("run", "--detach", "--init", "--pull=never", "--name", name,
            "--label", f"{OWNER}={owner}", "--label", f"{GENERATION}={record.generation}",
            "--label", f"{COMPONENT}=zap", "--label", f"{PARENT}={record.container_name}",
            *self._zap_resources(), "--network", f"container:{record.container_name}",
            "--mount", f"type=volume,source={volume},target=/scanner",
            self.settings.runtime_zap_image, timeout=self.settings.runtime_zap_start_timeout)

    async def _zap_status(self, record, *, runtime_ready: bool) -> dict:
        if not self.settings.runtime_zap_enabled:
            return {"zap_status": "disabled"}
        if record is None or not runtime_ready:
            return {"zap_status": "stopped"}
        try:
            info = await self._inspect_zap(record)
            if info and info.get("State", {}).get("Running"):
                health = info.get("State", {}).get("Health", {}).get("Status")
                if health == "healthy":
                    with suppress(KeyError, AttributeError):
                        self._zap_failures.pop((record.user_id, record.generation))
                    return {"zap_status": "ready"}
                if health == "starting":
                    return {"zap_status": "starting"}
            return {"zap_status": "failed", "zap_error": self._zap_error(record) or "ZAP 运行实例未就绪"}
        except (RuntimeError, TimeoutError):
            return {"zap_status": "unavailable", "zap_error": "ZAP 运行实例状态不可用，请检查服务配置"}
