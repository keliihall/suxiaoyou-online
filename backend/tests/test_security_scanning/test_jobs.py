"""Durability, admission and honest remote-stop semantics for scanner jobs."""

from __future__ import annotations

import asyncio
import json
import stat
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest

from app.security_scanning.jobs import (
    JobAdmissionError,
    JobStateError,
    RemoteSessionBindingError,
    SecurityScanJobService,
)


def _create(service, **overrides):
    values = {
        "connector_id": "security-zap", "session_id": "chat-one", "tool_name": "zap_start_active_scan",
        "args_snapshot": {"target": "https://authorized.example/app"},
        "scope_snapshot": ["https://authorized.example/app"], "workspace": "/private/workspace",
        "max_jobs_per_day": 100,
    }
    values.update(overrides)
    return service.create_job(**values)


@pytest.fixture
def service(tmp_path):
    return SecurityScanJobService(tmp_path / "private" / "jobs.sqlite3", cancel_timeout_seconds=0.02)


def test_database_and_directory_are_private(service):
    assert stat.S_IMODE(service.path.stat().st_mode) == 0o600
    assert stat.S_IMODE(service.path.parent.stat().st_mode) == 0o700


def test_database_symlinks_are_rejected(tmp_path):
    target = tmp_path / "target"
    target.write_text("untouched")
    link = tmp_path / "jobs.sqlite3"
    link.symlink_to(target)
    with pytest.raises(ValueError, match="symbolic link"):
        SecurityScanJobService(link)
    assert target.read_text() == "untouched"


def test_atomic_concurrency_admission_across_independent_instances(service):
    other = SecurityScanJobService(service.path)

    def attempt(index):
        try:
            return _create(service if index % 2 else other, max_concurrent_jobs=4).id
        except JobAdmissionError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(attempt, range(30)))
    assert results.count("concurrent_job_limit") == 26
    assert len({value for value in results if value != "concurrent_job_limit"}) == 4
    assert len(service.list_jobs("security-zap")) == 4
    assert _create(service, connector_id="security-pencheff").status == "queued"


def test_daily_limit_is_durable_counts_failures_and_resets_at_utc_day(tmp_path):
    clock = [datetime(2026, 11, 20, 23, 59, 59, tzinfo=timezone.utc)]
    service = SecurityScanJobService(tmp_path / "state" / "jobs.sqlite3", clock=lambda: clock[0])
    for _ in range(2):
        job = _create(service, max_jobs_per_day=2)
        service.fail(job.id, connector_id=job.connector_id)
    restarted = SecurityScanJobService(service.path, clock=lambda: clock[0])
    with pytest.raises(JobAdmissionError) as failure:
        _create(restarted, max_jobs_per_day=2)
    assert failure.value.code == "daily_job_limit"
    clock[0] += timedelta(seconds=1)
    assert _create(restarted, max_jobs_per_day=2).status == "queued"


def test_daily_admission_is_atomic_with_free_concurrency_slots(service):
    other = SecurityScanJobService(service.path)

    def attempt(index):
        chosen = service if index % 2 else other
        try:
            job = _create(chosen, max_concurrent_jobs=4, max_jobs_per_day=3)
            chosen.fail(job.id, connector_id=job.connector_id)
            return "admitted"
        except JobAdmissionError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(attempt, range(20)))
    assert results.count("admitted") == 3
    assert results.count("daily_job_limit") == 17


def test_public_dto_has_fixed_fields_and_keeps_snapshots_private(service):
    job = _create(service, args_snapshot={"private_input": "redacted-sensitive-context"})
    public = job.to_public_dict()
    assert set(public) == {
        "id", "connector_id", "session_id", "tool_name", "status", "created_at", "updated_at",
        "error_code", "external_id", "artifacts", "remote_stop_confirmed", "requires_acknowledgement",
    }
    assert "args_snapshot" not in public and "workspace" not in public and "result_snapshot" not in public
    assert "redacted-sensitive-context" not in json.dumps(public)
    assert "redacted-sensitive-context" not in repr(job)
    assert "/private/workspace" not in repr(job)
    assert service.get(job.id, connector_id="security-pencheff") is None
    assert service.fail(job.id, connector_id="security-pencheff") is None
    assert service.update_artifacts(job.id, connector_id="security-pencheff", artifacts=[]) is None
    assert service.get(job.id, connector_id="security-zap").status == "queued"


def test_history_is_latest_twenty_and_external_lookup_remains_scoped(service):
    first = _create(service)
    service.set_external_id(first.id, connector_id=first.connector_id, external_id="scan-first")
    service.fail(first.id, connector_id=first.connector_id)
    latest = first
    for _ in range(25):
        latest = _create(service)
        service.fail(latest.id, connector_id=latest.connector_id)
    history = service.list_jobs("security-zap")
    assert len(history) == 20
    assert history[0].id == latest.id
    assert first.id not in {item.id for item in history}
    assert service.find_by_external_id("security-zap", "scan-first", "chat-one").id == first.id
    assert service.find_by_external_id("security-pencheff", "scan-first", "chat-one") is None
    assert service.find_by_external_id("security-zap", "scan-first", "other-chat") is None
    with pytest.raises(ValueError):
        service.list_jobs("security-zap", limit=1000)


def test_restart_marks_active_unknown_without_replay_or_silent_quota_release(service):
    queued = _create(service, max_concurrent_jobs=4)
    running = _create(service, max_concurrent_jobs=4)
    requested = _create(service, max_concurrent_jobs=4)
    service._update(running.id, running.connector_id, {"status": "running"})
    service._update(requested.id, requested.connector_id, {"status": "cancel_requested"})
    restarted = SecurityScanJobService(service.path)
    assert restarted.recover_interrupted_jobs() == 3
    assert restarted.recover_interrupted_jobs() == 0
    assert restarted._tasks == {}
    for original in (queued, running, requested):
        current = restarted.get(original.id, connector_id=original.connector_id)
        assert current.status == "unknown"
        assert current.error_code == "process_restarted"
        assert current.remote_stop_confirmed is False
    with pytest.raises(JobAdmissionError) as failure:
        _create(restarted, max_concurrent_jobs=4)
    assert failure.value.code == "unknown_jobs_require_acknowledgement"


def test_unknown_requires_explicit_acknowledgement_and_remains_unknown(service):
    job = _create(service)
    service.mark_unknown(job.id, connector_id=job.connector_id, error_code="remote_status_unknown")
    with pytest.raises(ValueError):
        service.acknowledge_unknown(job.id, connector_id=job.connector_id)
    assert service.get(job.id, connector_id=job.connector_id).to_public_dict()["requires_acknowledgement"] is True
    acknowledged = service.acknowledge_unknown(
        job.id, connector_id=job.connector_id, acknowledge_remote_may_run=True,
    )
    assert acknowledged.status == "unknown"
    assert acknowledged.remote_stop_confirmed is False
    assert acknowledged.to_public_dict()["requires_acknowledgement"] is False
    assert _create(service).status == "queued"


@pytest.mark.asyncio
async def test_background_callback_runs_once_and_persists_result_and_artifacts(service):
    job = _create(service)
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def runner(current):
        calls.append(current.id)
        entered.set()
        await release.wait()
        service.update_artifacts(current.id, connector_id=current.connector_id, artifacts=["reports/result.html"])
        return {"findings": 3}

    task = service.start(job.id, connector_id=job.connector_id, runner=runner)
    assert service.start(job.id, connector_id=job.connector_id, runner=runner) is task
    await asyncio.wait_for(entered.wait(), 1)
    assert service.get(job.id, connector_id=job.connector_id).status == "running"
    release.set()
    await asyncio.wait_for(task, 1)
    current = SecurityScanJobService(service.path).get(job.id, connector_id=job.connector_id)
    assert calls == [job.id]
    assert current.status == "succeeded"
    assert current.result_snapshot == {"findings": 3}
    assert current.artifacts == [{"path": "reports/result.html", "name": "result.html"}]
    with pytest.raises(JobStateError):
        service.start(job.id, connector_id=job.connector_id, runner=runner)


@pytest.mark.asyncio
async def test_explicit_unknown_remote_state_is_not_automatically_completed_or_cancelled(service):
    job = _create(service)
    stops = []

    async def runner(current):
        service.set_external_id(current.id, connector_id=current.connector_id, external_id="still-running")
        service.mark_unknown(current.id, connector_id=current.connector_id)
        return {"status": "running"}

    async def remote_stop(current):
        stops.append(current.id)
        return True

    await service.start(job.id, connector_id=job.connector_id, runner=runner, cancel_handler=remote_stop)
    current = service.get(job.id, connector_id=job.connector_id)
    assert current.status == "unknown"
    assert current.result_snapshot is None
    assert stops == []
    restarted = SecurityScanJobService(service.path)
    restarted.register_cancel_handler(job.connector_id, remote_stop)
    cancelled = await restarted.cancel(job.id, connector_id=job.connector_id)
    assert cancelled.status == "cancelled" and cancelled.remote_stop_confirmed is True


@pytest.mark.asyncio
async def test_explicit_result_is_not_overwritten_by_runner_return_value(service):
    job = _create(service)

    async def runner(current):
        service.complete(current.id, connector_id=current.connector_id, result_snapshot={"verified": True})
        return {"discarded": True}

    await service.start(job.id, connector_id=job.connector_id, runner=runner)
    assert service.get(job.id, connector_id=job.connector_id).result_snapshot == {"verified": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmed", [True, False, {"success": True}])
async def test_cancel_never_equates_local_cancel_to_remote_stop(service, confirmed):
    job = _create(service)
    entered = asyncio.Event()
    stops = []

    async def runner(current):
        service.set_external_id(current.id, connector_id=current.connector_id, external_id="scan-17")
        entered.set()
        await asyncio.Event().wait()

    async def remote_stop(current):
        stops.append(current.external_id)
        return confirmed

    task = service.start(job.id, connector_id=job.connector_id, runner=runner, cancel_handler=remote_stop)
    await asyncio.wait_for(entered.wait(), 1)
    current = await service.cancel(job.id, connector_id=job.connector_id)
    await asyncio.wait_for(task, 1)
    assert stops == ["scan-17"]
    assert current.status == ("cancelled" if confirmed is True else "unknown")
    assert current.remote_stop_confirmed is (confirmed is True)
    if confirmed is not True:
        with pytest.raises(JobAdmissionError):
            _create(service)


@pytest.mark.asyncio
async def test_queued_cancel_does_not_call_remote_or_claim_confirmation(service):
    job = _create(service)
    stops = []

    async def remote_stop(current):
        stops.append(current.id)
        return True

    service.register_cancel_handler(job.connector_id, remote_stop)
    current = await service.cancel(job.id, connector_id=job.connector_id)
    assert current.status == "cancelled"
    assert current.remote_stop_confirmed is False
    assert stops == []
    assert _create(service).status == "queued"


@pytest.mark.asyncio
async def test_foreign_connector_cannot_cancel_or_start_job(service):
    job = _create(service)

    async def runner(current):
        pytest.fail("foreign connector must not execute callback")

    assert await service.cancel(job.id, connector_id="security-pencheff") is None
    with pytest.raises(JobStateError):
        service.start(job.id, connector_id="security-pencheff", runner=runner)
    assert service.get(job.id, connector_id=job.connector_id).status == "queued"


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmed", [True, False])
async def test_timeout_tries_remote_stop_and_persists_honest_state(service, confirmed):
    job = _create(service, max_job_seconds=0.02)
    stops = []

    async def runner(current):
        await asyncio.Event().wait()

    async def stop(current):
        stops.append(current.id)
        return confirmed

    task = service.start(job.id, connector_id=job.connector_id, runner=runner, cancel_handler=stop)
    await asyncio.wait_for(task, 1)
    current = service.get(job.id, connector_id=job.connector_id)
    assert current.status == ("cancelled" if confirmed else "unknown")
    assert current.remote_stop_confirmed is confirmed
    assert current.error_code == "job_timeout"
    assert stops == [job.id]


@pytest.mark.asyncio
async def test_runner_exception_records_code_without_exception_secret(service):
    job = _create(service)

    async def runner(current):
        raise RuntimeError("SENSITIVE_REQUEST_TOKEN_TEST")

    await service.start(job.id, connector_id=job.connector_id, runner=runner)
    current = service.get(job.id, connector_id=job.connector_id)
    assert current.status == "unknown"
    assert current.error_code == "runner_failed"
    assert b"SENSITIVE_REQUEST_TOKEN_TEST" not in service.path.read_bytes()


@pytest.mark.asyncio
async def test_unresponsive_remote_stop_is_bounded_and_cannot_later_claim_success(service):
    job = _create(service)
    entered, release_stop = asyncio.Event(), asyncio.Event()

    async def runner(current):
        entered.set()
        await asyncio.Event().wait()

    async def stop(current):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await release_stop.wait()
            return True

    task = service.start(job.id, connector_id=job.connector_id, runner=runner, cancel_handler=stop)
    await asyncio.wait_for(entered.wait(), 1)
    current = await asyncio.wait_for(service.cancel(job.id, connector_id=job.connector_id), 1)
    assert current.status == "unknown" and current.remote_stop_confirmed is False
    release_stop.set()
    await asyncio.wait_for(task, 1)
    await asyncio.sleep(0)
    assert service.get(job.id, connector_id=job.connector_id).status == "unknown"


@pytest.mark.asyncio
async def test_shutdown_keeps_unconfirmed_remote_scan_unknown_and_never_restarts(service):
    job = _create(service)
    entered = asyncio.Event()

    async def runner(current):
        entered.set()
        await asyncio.Event().wait()

    task = service.start(job.id, connector_id=job.connector_id, runner=runner)
    await asyncio.wait_for(entered.wait(), 1)
    await asyncio.wait_for(service.shutdown(), 1)
    await asyncio.gather(task, return_exceptions=True)
    current = service.get(job.id, connector_id=job.connector_id)
    assert current.status == "unknown"
    assert current.error_code == "runtime_shutdown"
    assert current.remote_stop_confirmed is False
    restarted = SecurityScanJobService(service.path)
    assert restarted.recover_interrupted_jobs() == 0
    assert restarted._tasks == {}
    with pytest.raises(JobStateError):
        service.start(job.id, connector_id=job.connector_id, runner=runner)


@pytest.mark.asyncio
async def test_shutdown_cancels_never_started_queue_without_claiming_remote_stop(service):
    job = _create(service)
    await service.shutdown()
    current = service.get(job.id, connector_id=job.connector_id)
    assert current.status == "cancelled"
    assert current.remote_stop_confirmed is False


@pytest.mark.asyncio
async def test_actual_completion_during_stop_is_not_overwritten_by_cancellation(service):
    job = _create(service)
    entered = asyncio.Event()

    async def runner(current):
        entered.set()
        await asyncio.Event().wait()

    async def stop(current):
        service.complete(current.id, connector_id=current.connector_id, result_snapshot={"remote_completed": True})
        return True

    task = service.start(job.id, connector_id=job.connector_id, runner=runner, cancel_handler=stop)
    await asyncio.wait_for(entered.wait(), 1)
    current = await service.cancel(job.id, connector_id=job.connector_id)
    await asyncio.wait_for(task, 1)
    assert current.status == "succeeded"
    assert current.result_snapshot == {"remote_completed": True}


def test_binding_is_durable_connector_and_chat_scoped_and_cannot_expand_scope(service):
    binding = service.bind_remote_session(
        connector_id="security-pencheff", external_id="remote-session-17", session_id="chat-one",
        scope_snapshot=["https://authorized.example/app"],
    )
    assert service.bind_remote_session(**{key: value for key, value in binding.items() if key != "created_at"}) == binding
    with pytest.raises(RemoteSessionBindingError):
        service.bind_remote_session(
            connector_id="security-pencheff", external_id="remote-session-17", session_id="other-chat",
            scope_snapshot=["https://authorized.example/app"],
        )
    with pytest.raises(RemoteSessionBindingError):
        service.bind_remote_session(
            connector_id="security-pencheff", external_id="remote-session-17", session_id="chat-one",
            scope_snapshot=["https://other.example"],
        )
    assert service.get_remote_session(connector_id="security-zap", external_id="remote-session-17") is None
    restarted = SecurityScanJobService(service.path)
    assert restarted.get_remote_session(connector_id="security-pencheff", external_id="remote-session-17") == binding


def test_result_limit_artifact_allowlist_and_machine_error_codes(service):
    job = _create(service)
    with pytest.raises(ValueError, match="size limit"):
        service.complete(job.id, connector_id=job.connector_id, result_snapshot={"body": "x" * (1024 * 1024)})
    with pytest.raises(ValueError, match="artifact fields"):
        service.update_artifacts(job.id, connector_id=job.connector_id, artifacts=[{"path": "report.html", "secret": "never-export"}])
    with pytest.raises(ValueError, match="machine-readable"):
        service.fail(job.id, connector_id=job.connector_id, error_code="raw exception with token")
    service.mark_unknown(job.id, connector_id=job.connector_id)
    completed = service.complete(job.id, connector_id=job.connector_id, result_snapshot={"actual_remote_status": "completed"})
    assert completed.status == "succeeded"
    assert completed.admission_released is True
