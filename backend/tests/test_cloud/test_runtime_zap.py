"""Docker-boundary unit tests: no real daemon, scanner, model, or target calls."""
from __future__ import annotations

import json

import pytest
import pytest_asyncio

from app.cloud.config import CloudSettings
from app.cloud.database import Database
from app.cloud.identity import create_user
from app.cloud.models import CloudBase
from app.cloud.runtime import RuntimeSupervisor, RuntimeUnavailable
from app.cloud.runtime_zap import COMPONENT, GENERATION, OWNER, PARENT, ZAP_ENV, names


class DockerBoundary:
    def __init__(self):
        self.calls, self.containers, self.volumes = [], {}, {}
        self.environments = {}
        self.fail_init = self.fail_scanner = False

    @staticmethod
    def values(args, key):
        return [args[index + 1] for index, arg in enumerate(args[:-1]) if arg == key]

    async def __call__(self, *args, env=None, **_kwargs):
        self.calls.append(args)
        if args[:2] == ("volume", "inspect"):
            info = self.volumes.get(args[2])
            return json.dumps([info]) if info else None
        if args[:2] == ("volume", "create"):
            self.volumes[args[-1]] = {"Name": args[-1], "Labels": dict(
                item.split("=", 1) for item in self.values(args, "--label"))}
            return args[-1]
        if args[:2] == ("container", "inspect"):
            info = self.containers.get(args[2])
            return json.dumps([info]) if info else None
        if args[0] == "run":
            if "--rm" in args:
                if self.fail_init:
                    raise RuntimeUnavailable("unit scanner initialization failure")
                return ""
            name = self.values(args, "--name")[0]
            scanner = name.startswith("sxy-zap-")
            if scanner and self.fail_scanner:
                raise RuntimeUnavailable("unit scanner startup failure")
            mounts = []
            for mount in self.values(args, "--mount"):
                fields = dict(item.split("=", 1) if "=" in item else (item, "true") for item in mount.split(","))
                mounts.append({"Destination": fields["target"], "Name": fields["source"], "RW": "readonly" not in fields})
            self.containers[name] = {
                "Id": name + "-id",
                "Config": {"Labels": dict(item.split("=", 1) for item in self.values(args, "--label"))},
                "State": {"Running": True, **({"Health": {"Status": "starting"}} if scanner else {})},
                "HostConfig": {"NetworkMode": (self.values(args, "--network") or ["bridge"])[0]},
                "Mounts": mounts,
                "NetworkSettings": {"Ports": {} if scanner else {"8080/tcp": [{"HostIp": "127.0.0.1", "HostPort": "49101"}]}},
            }
            if env is not None:
                self.environments[name] = env
            return name + "-id"
        if args[0] == "stop":
            self.containers[args[-1]]["State"]["Running"] = False
        if args[0] == "rm":
            self.containers.pop(args[-1], None)
        return ""


@pytest_asyncio.fixture
async def tenant_runtime(tmp_path, monkeypatch):
    settings = CloudSettings(environment="test", database_url="sqlite+aiosqlite://",
                             data_dir=tmp_path / "data", runtime_zap_enabled=True)
    database = Database(settings)
    async with database.engine.begin() as connection:
        await connection.run_sync(CloudBase.metadata.create_all)
    async with database.sessions() as session:
        users = [(await create_user(session, email=f"{name}@example.test",
                  password="offline-test-password-2026")).id for name in ("alice", "bob")]
        await session.commit()
    supervisor = RuntimeSupervisor(database, settings)
    docker = DockerBoundary()
    monkeypatch.setattr(supervisor, "_docker", docker)
    async def healthy(_base):
        return True
    monkeypatch.setattr(supervisor, "_healthy", healthy)
    yield supervisor, docker, users
    await database.close()


async def test_default_disabled_preserves_engine_only_lifecycle(tenant_runtime):
    supervisor, docker, (alice, _) = tenant_runtime
    supervisor.settings.runtime_zap_enabled = False
    assert CloudSettings().runtime_zap_enabled is False
    result = await supervisor.start(alice)
    assert result["ready"] and result["zap_status"] == "disabled"
    record = await supervisor.record(alice)
    assert all(mount["Destination"] != "/tenant-zap" for mount in docker.containers[record.container_name]["Mounts"])
    assert not (ZAP_ENV.keys() & docker.environments[record.container_name].keys())
    await supervisor.stop(alice)
    assert not any("sxy-zap-" in " ".join(call) for call in docker.calls)


async def test_scanners_are_isolated_loopback_sidecars_and_engine_mount_is_readonly(tenant_runtime):
    supervisor, docker, users = tenant_runtime
    supervisor.settings.runtime_security_target_cidrs = "192.0.2.0/24"
    for user_id in users:
        result = await supervisor.start(user_id)
        assert result["ready"] and result["zap_status"] == "starting"
        record = await supervisor.record(user_id)
        owner, scanner, volume = names(user_id)
        assert docker.volumes[volume]["Labels"] == {OWNER: owner, COMPONENT: "zap"}
        sidecar = docker.containers[scanner]
        assert sidecar["Config"]["Labels"][GENERATION] == str(record.generation)
        assert sidecar["Config"]["Labels"][PARENT] == record.container_name
        assert sidecar["HostConfig"]["NetworkMode"] == f"container:{record.container_name}"
        assert not sidecar["NetworkSettings"]["Ports"]
        runtime = docker.containers[record.container_name]
        mount = next(mount for mount in runtime["Mounts"] if mount["Destination"] == "/tenant-zap")
        assert mount == {"Destination": "/tenant-zap", "Name": volume, "RW": False}
        assert {key: docker.environments[record.container_name][key] for key in ZAP_ENV} == ZAP_ENV
        assert docker.environments[record.container_name]["SUXIAOYOU_SECURITY_TARGET_CIDRS"] == "192.0.2.0/24"
        call = next(call for call in docker.calls if "--name" in call and scanner in call)
        assert "--publish" not in call and "--privileged" not in call
        assert all(flag in call for flag in ("--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges:true", "--pull=never"))
        assert DockerBoundary.values(call, "--user") == ["10001:10001"]
        assert DockerBoundary.values(call, "--memory") == ["1536m"]
        assert DockerBoundary.values(call, "--pids-limit") == ["256"]
        sidecar["State"]["Health"]["Status"] = "healthy"
        assert (await supervisor.status(user_id))["zap_status"] == "ready"
    assert names(users[0])[1:] != names(users[1])[1:]


@pytest.mark.parametrize("failure", ["fail_init", "fail_scanner"])
async def test_scanner_failure_remains_visible_without_disabling_original_engine(tenant_runtime, failure):
    supervisor, docker, (alice, _) = tenant_runtime
    setattr(docker, failure, True)
    result = await supervisor.start(alice)
    assert result["ready"] and result["status"] == "ready"
    assert result["zap_status"] == "failed" and result["zap_error"]
    assert "unit scanner" not in result["zap_error"]
    await supervisor.endpoint(alice)
    assert (await supervisor.record(alice)).state == "running"


@pytest.mark.parametrize("label,bad_value", [(OWNER, "foreign"), (GENERATION, "999"), (COMPONENT, "foreign"), (PARENT, "foreign")])
async def test_restart_refuses_foreign_or_stale_sidecar_before_touching_either_container(tenant_runtime, label, bad_value):
    supervisor, docker, (alice, _) = tenant_runtime
    await supervisor.start(alice)
    _, scanner, _ = names(alice)
    docker.containers[scanner]["Config"]["Labels"][label] = bad_value
    docker.calls.clear()
    with pytest.raises(RuntimeUnavailable, match="归属|代次"):
        await supervisor.start(alice, restart=True)
    assert not any(call[0] in {"stop", "rm", "run"} for call in docker.calls)
    assert (await supervisor.status(alice))["zap_status"] == "unavailable"


async def test_foreign_scanner_volume_is_never_mounted_or_modified(tenant_runtime):
    supervisor, docker, (alice, _) = tenant_runtime
    _, _, volume = names(alice)
    original = {"Name": volume, "Labels": {OWNER: "another-owner", COMPONENT: "zap"}}
    docker.volumes[volume] = original.copy()
    result = await supervisor.start(alice)
    assert result["ready"] and result["zap_status"] == "failed"
    record = await supervisor.record(alice)
    assert docker.volumes[volume] == original
    assert not any(mount["Name"] == volume for mount in docker.containers[record.container_name]["Mounts"])
    assert not any(call[0] == "run" and f"type=volume,source={volume},target=/scanner" in call for call in docker.calls)


async def test_restart_and_disabled_feature_stop_remove_sidecar_before_engine_and_retain_private_volume(tenant_runtime):
    supervisor, docker, (alice, _) = tenant_runtime
    await supervisor.start(alice)
    old = await supervisor.record(alice)
    _, scanner, volume = names(alice)
    docker.calls.clear()
    await supervisor.start(alice, restart=True)
    stop_names = [call[-1] for call in docker.calls if call[0] == "stop"]
    assert stop_names == [scanner, old.container_name]
    current = await supervisor.record(alice)
    assert current.generation == old.generation + 1
    assert docker.containers[scanner]["Config"]["Labels"][GENERATION] == str(current.generation)
    supervisor.settings.runtime_zap_enabled = False
    docker.calls.clear()
    result = await supervisor.stop(alice)
    assert not result["ready"]
    assert [call[-1] for call in docker.calls if call[0] == "stop"] == [scanner, current.container_name]
    assert scanner not in docker.containers and current.container_name not in docker.containers
    assert volume in docker.volumes
