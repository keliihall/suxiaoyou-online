"""Private, durable security jobs; remote cancellation is never inferred locally.

Each tenant/runtime owns an explicitly supplied database path. Admission and
state changes use SQLite transactions, so independent service instances cannot
exceed the same connector's concurrency or UTC daily limits. A restart marks
interrupted jobs unknown and never replays a scan.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import stat
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import RLock
from typing import Any, Awaitable, Callable, Iterator
from uuid import uuid4


JOB_STATUSES = frozenset({
    "queued", "running", "cancel_requested", "succeeded", "failed", "cancelled", "unknown",
})
TERMINAL_STATUSES = frozenset({"succeeded", "failed", "cancelled"})
_IDENTIFIER = re.compile(r"^[A-Za-z0-9_.:-]{1,256}$")
_ERROR_CODE = re.compile(r"^[a-z][a-z0-9_]{0,95}$")
_MAX_RESULT_BYTES = 1024 * 1024
_MAX_ARGS_BYTES = 64 * 1024


class JobAdmissionError(RuntimeError):
    """A durable limit or unresolved prior scan prevents a new job."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class JobStateError(RuntimeError):
    """A requested transition is not valid for this durable job."""


class RemoteSessionBindingError(ValueError):
    """A scanner context/session is already owned by a different chat/scope."""


@dataclass(frozen=True)
class SecurityScanJob:
    id: str
    connector_id: str
    session_id: str
    tool_name: str
    status: str
    created_at: str
    updated_at: str
    error_code: str | None
    external_id: str | None
    artifacts: list[dict[str, Any]]
    remote_stop_confirmed: bool
    args_snapshot: dict[str, Any] = field(repr=False)
    scope_snapshot: list[str] = field(repr=False)
    workspace: str = field(repr=False)
    max_job_seconds: float
    result_snapshot: dict[str, Any] | None = field(default=None, repr=False)
    admission_released: bool = False

    def to_public_dict(self) -> dict[str, Any]:
        """Explicit API allowlist; private arguments, workspace and result stay out."""
        return {
            "id": self.id,
            "connector_id": self.connector_id,
            "session_id": self.session_id,
            "tool_name": self.tool_name,
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "error_code": self.error_code,
            "external_id": self.external_id,
            "artifacts": [dict(item) for item in self.artifacts],
            "remote_stop_confirmed": self.remote_stop_confirmed,
            "requires_acknowledgement": self.status == "unknown" and not self.admission_released,
        }


JobRunner = Callable[[SecurityScanJob], Awaitable[dict[str, Any] | None]]
CancelHandler = Callable[[SecurityScanJob], Awaitable[bool]]


def _identifier(value: str, label: str) -> str:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise ValueError(f"Invalid {label}")
    return value


def _string(value: str, *, limit: int, label: str) -> str:
    if (
        not isinstance(value, str) or not value or len(value) > limit
        or any(ord(char) < 32 for char in value)
    ):
        raise ValueError(f"Invalid {label}")
    return value


def _json(value: Any, *, max_bytes: int) -> str:
    try:
        encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        size = len(encoded.encode("utf-8"))
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise ValueError("Job snapshot must contain JSON values") from exc
    if size > max_bytes:
        raise ValueError("Job snapshot exceeds its size limit")
    return encoded


def _scope(value: list[str]) -> list[str]:
    if not isinstance(value, list) or len(value) > 50:
        raise ValueError("Invalid scope snapshot")
    return [_string(item, limit=2048, label="scope") for item in value]


def _artifacts(value: list[dict[str, Any] | str]) -> list[dict[str, Any]]:
    if not isinstance(value, list) or len(value) > 100:
        raise ValueError("Invalid artifacts")
    result = []
    fields = {"id", "path", "name", "mime_type", "size", "sha256", "kind"}
    for item in value:
        if isinstance(item, str):
            item = {"path": item, "name": Path(item).name}
        if not isinstance(item, dict) or not set(item).issubset(fields):
            raise ValueError("Invalid artifact fields")
        clean: dict[str, Any] = {}
        for key, field in item.items():
            if key == "size":
                if type(field) is not int or field < 0:
                    raise ValueError("Invalid artifact size")
                clean[key] = field
            else:
                clean[key] = _string(field, limit=4096 if key == "path" else 512, label="artifact")
        if not clean.get("path") and not clean.get("id"):
            raise ValueError("Artifact needs a path or identifier")
        result.append(clean)
    _json(result, max_bytes=_MAX_RESULT_BYTES)
    return result


class SecurityScanJobService:
    """Own private durable jobs and the currently running asynchronous callbacks."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        clock: Callable[[], datetime] | None = None,
        cancel_timeout_seconds: float = 10,
    ) -> None:
        self.path = Path(db_path).expanduser().absolute()
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        if not 0 < cancel_timeout_seconds <= 60:
            raise ValueError("Invalid remote cancellation timeout")
        self._cancel_timeout_seconds = cancel_timeout_seconds
        self._db_lock = RLock()
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._runner_tasks: dict[str, asyncio.Task[Any]] = {}
        self._cancel_locks: dict[str, asyncio.Lock] = {}
        self._cancel_handlers: dict[str, CancelHandler] = {}
        self._job_cancel_handlers: dict[str, CancelHandler] = {}
        self._detached_tasks: set[asyncio.Task[Any]] = set()
        self._closing = False
        self._prepare_storage()
        with self._transaction() as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS security_scan_jobs (
                    id TEXT PRIMARY KEY,
                    connector_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    tool_name TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN
                        ('queued','running','cancel_requested','succeeded','failed','cancelled','unknown')),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    error_code TEXT,
                    external_id TEXT,
                    artifacts_json TEXT NOT NULL DEFAULT '[]',
                    remote_stop_confirmed INTEGER NOT NULL DEFAULT 0,
                    args_json TEXT NOT NULL,
                    scope_json TEXT NOT NULL,
                    workspace TEXT NOT NULL,
                    max_job_seconds REAL NOT NULL,
                    result_json TEXT,
                    admission_released INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS security_scan_jobs_connector_created
                    ON security_scan_jobs(connector_id, created_at DESC);
                CREATE TABLE IF NOT EXISTS security_scan_remote_sessions (
                    connector_id TEXT NOT NULL,
                    external_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    scope_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(connector_id, external_id)
                );
            """)

    def _prepare_storage(self) -> None:
        parent = self.path.parent
        if parent.is_symlink() or self.path.is_symlink():
            raise ValueError("Security job storage cannot be a symbolic link")
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not parent.is_dir():
            raise ValueError("Security job storage needs a private directory")
        parent.chmod(0o700)
        descriptor = os.open(self.path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or (hasattr(os, "getuid") and info.st_uid != os.getuid()):
                raise ValueError("Security job storage must be an owned regular file")
            os.fchmod(descriptor, 0o600)
        finally:
            os.close(descriptor)

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._db_lock:
            connection = sqlite3.connect(self.path, timeout=10, isolation_level=None)
            connection.row_factory = sqlite3.Row
            try:
                connection.execute("PRAGMA trusted_schema=OFF")
                connection.execute("BEGIN IMMEDIATE")
                yield connection
                if connection.in_transaction:
                    connection.commit()
            except BaseException:
                if connection.in_transaction:
                    connection.rollback()
                raise
            finally:
                connection.close()

    def _now(self) -> datetime:
        value = self._clock()
        if value.tzinfo is None:
            raise ValueError("Job clock must include a timezone")
        return value.astimezone(timezone.utc)

    def _timestamp(self) -> str:
        return self._now().isoformat(timespec="microseconds").replace("+00:00", "Z")

    @staticmethod
    def _from_row(row: sqlite3.Row) -> SecurityScanJob:
        return SecurityScanJob(
            id=row["id"], connector_id=row["connector_id"], session_id=row["session_id"],
            tool_name=row["tool_name"], status=row["status"], created_at=row["created_at"],
            updated_at=row["updated_at"], error_code=row["error_code"], external_id=row["external_id"],
            artifacts=json.loads(row["artifacts_json"]),
            remote_stop_confirmed=bool(row["remote_stop_confirmed"]),
            args_snapshot=json.loads(row["args_json"]), scope_snapshot=json.loads(row["scope_json"]),
            workspace=row["workspace"], max_job_seconds=row["max_job_seconds"],
            result_snapshot=json.loads(row["result_json"]) if row["result_json"] else None,
            admission_released=bool(row["admission_released"]),
        )

    def create_job(
        self, *, connector_id: str, session_id: str, tool_name: str,
        args_snapshot: dict[str, Any], scope_snapshot: list[str], workspace: str,
        max_concurrent_jobs: int = 1, max_jobs_per_day: int = 20,
        max_job_seconds: float = 1800,
    ) -> SecurityScanJob:
        """Atomically admit and queue one scan; failures never create a job."""
        if self._closing:
            raise JobStateError("Security job service is shutting down")
        _identifier(connector_id, "connector identifier")
        _identifier(session_id, "session identifier")
        _identifier(tool_name, "tool name")
        _string(workspace, limit=4096, label="workspace")
        if not isinstance(args_snapshot, dict):
            raise ValueError("Job arguments must be an object")
        args_json = _json(args_snapshot, max_bytes=_MAX_ARGS_BYTES)
        scope_json = _json(_scope(scope_snapshot), max_bytes=_MAX_ARGS_BYTES)
        if type(max_concurrent_jobs) is not int or not 1 <= max_concurrent_jobs <= 4:
            raise ValueError("Invalid job concurrency limit")
        if type(max_jobs_per_day) is not int or not 1 <= max_jobs_per_day <= 100:
            raise ValueError("Invalid daily job limit")
        if isinstance(max_job_seconds, bool) or not isinstance(max_job_seconds, (int, float)) or not 0 < max_job_seconds <= 7200:
            raise ValueError("Invalid job duration limit")
        now = self._now()
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        day_end = day_start + timedelta(days=1)
        start = day_start.isoformat(timespec="microseconds").replace("+00:00", "Z")
        end = day_end.isoformat(timespec="microseconds").replace("+00:00", "Z")
        timestamp = now.isoformat(timespec="microseconds").replace("+00:00", "Z")
        job_id = uuid4().hex
        with self._transaction() as connection:
            unknown = connection.execute(
                "SELECT 1 FROM security_scan_jobs WHERE connector_id=? AND status='unknown' "
                "AND admission_released=0 LIMIT 1", (connector_id,),
            ).fetchone()
            if unknown is not None:
                raise JobAdmissionError("unknown_jobs_require_acknowledgement")
            active = connection.execute(
                "SELECT COUNT(*) FROM security_scan_jobs WHERE connector_id=? "
                "AND status IN ('queued','running','cancel_requested')", (connector_id,),
            ).fetchone()[0]
            if active >= max_concurrent_jobs:
                raise JobAdmissionError("concurrent_job_limit")
            today = connection.execute(
                "SELECT COUNT(*) FROM security_scan_jobs WHERE connector_id=? AND created_at>=? AND created_at<?",
                (connector_id, start, end),
            ).fetchone()[0]
            if today >= max_jobs_per_day:
                raise JobAdmissionError("daily_job_limit")
            connection.execute(
                "INSERT INTO security_scan_jobs "
                "(id,connector_id,session_id,tool_name,status,created_at,updated_at,args_json,scope_json,workspace,max_job_seconds) "
                "VALUES (?,?,?,?,'queued',?,?,?,?,?,?)",
                (job_id, connector_id, session_id, tool_name, timestamp, timestamp,
                 args_json, scope_json, workspace, max_job_seconds),
            )
            row = connection.execute("SELECT * FROM security_scan_jobs WHERE id=?", (job_id,)).fetchone()
        return self._from_row(row)

    def get(self, job_id: str, *, connector_id: str) -> SecurityScanJob | None:
        """An opaque job ID never grants access across connector boundaries."""
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT * FROM security_scan_jobs WHERE id=? AND connector_id=?", (job_id, connector_id),
            ).fetchone()
        return self._from_row(row) if row is not None else None

    def list_jobs(self, connector_id: str, *, limit: int = 20) -> list[SecurityScanJob]:
        if type(limit) is not int or not 1 <= limit <= 20:
            raise ValueError("Job history limit must be between 1 and 20")
        with self._transaction() as connection:
            rows = connection.execute(
                "SELECT * FROM security_scan_jobs WHERE connector_id=? ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (connector_id, limit),
            ).fetchall()
        return [self._from_row(row) for row in rows]

    def find_by_external_id(
        self, connector_id: str, external_id: str, session_id: str,
    ) -> SecurityScanJob | None:
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT * FROM security_scan_jobs WHERE connector_id=? AND external_id=? AND session_id=? "
                "ORDER BY created_at DESC,rowid DESC LIMIT 1", (connector_id, external_id, session_id),
            ).fetchone()
        return self._from_row(row) if row is not None else None

    def _update(
        self, job_id: str, connector_id: str, values: dict[str, Any],
        *, from_statuses: set[str] | frozenset[str] | None = None,
    ) -> SecurityScanJob | None:
        allowed_fields = {
            "status", "error_code", "external_id", "artifacts_json", "remote_stop_confirmed",
            "result_json", "admission_released",
        }
        if not values or not set(values).issubset(allowed_fields):
            raise ValueError("Invalid job update")
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT * FROM security_scan_jobs WHERE id=? AND connector_id=?", (job_id, connector_id),
            ).fetchone()
            if row is None:
                return None
            if from_statuses is not None and row["status"] not in from_statuses:
                return self._from_row(row)
            values = {**values, "updated_at": self._timestamp()}
            assignments = ",".join(f"{field}=?" for field in values)
            connection.execute(
                f"UPDATE security_scan_jobs SET {assignments} WHERE id=? AND connector_id=?",
                (*values.values(), job_id, connector_id),
            )
            row = connection.execute("SELECT * FROM security_scan_jobs WHERE id=?", (job_id,)).fetchone()
        return self._from_row(row)

    def complete(
        self, job_id: str, *, connector_id: str, result_snapshot: dict[str, Any] | None = None,
        artifacts: list[dict[str, Any] | str] | None = None,
    ) -> SecurityScanJob | None:
        values: dict[str, Any] = {"status": "succeeded", "error_code": None, "admission_released": 1}
        if result_snapshot is not None:
            if not isinstance(result_snapshot, dict):
                raise ValueError("Job result must be an object")
            values["result_json"] = _json(result_snapshot, max_bytes=_MAX_RESULT_BYTES)
        if artifacts is not None:
            values["artifacts_json"] = _json(_artifacts(artifacts), max_bytes=_MAX_RESULT_BYTES)
        return self._update(job_id, connector_id, values, from_statuses={"running", "cancel_requested", "unknown"})

    def fail(self, job_id: str, *, connector_id: str, error_code: str = "scan_failed") -> SecurityScanJob | None:
        if not _ERROR_CODE.fullmatch(error_code):
            raise ValueError("Job error must be a machine-readable code")
        return self._update(
            job_id, connector_id,
            {"status": "failed", "error_code": error_code, "admission_released": 1},
            from_statuses={"queued", "running", "cancel_requested", "unknown"},
        )

    def mark_unknown(
        self, job_id: str, *, connector_id: str, error_code: str = "remote_status_unknown",
    ) -> SecurityScanJob | None:
        if not _ERROR_CODE.fullmatch(error_code):
            raise ValueError("Job error must be a machine-readable code")
        return self._update(
            job_id, connector_id,
            {"status": "unknown", "error_code": error_code, "remote_stop_confirmed": 0, "admission_released": 0},
            from_statuses={"queued", "running", "cancel_requested"},
        )

    def set_external_id(self, job_id: str, *, connector_id: str, external_id: str) -> SecurityScanJob | None:
        return self._update(
            job_id, connector_id,
            {"external_id": _string(external_id, limit=512, label="external job identifier")},
            from_statuses={"queued", "running", "cancel_requested", "unknown"},
        )

    def update_artifacts(
        self, job_id: str, *, connector_id: str, artifacts: list[dict[str, Any] | str],
    ) -> SecurityScanJob | None:
        return self._update(
            job_id, connector_id,
            {"artifacts_json": _json(_artifacts(artifacts), max_bytes=_MAX_RESULT_BYTES)},
        )

    def recover_interrupted_jobs(self) -> int:
        """Call once during startup, before accepting jobs; never starts callbacks."""
        if self._tasks:
            raise JobStateError("Cannot recover while local jobs are running")
        with self._transaction() as connection:
            cursor = connection.execute(
                "UPDATE security_scan_jobs SET status='unknown', error_code='process_restarted', "
                "remote_stop_confirmed=0, admission_released=0, updated_at=? "
                "WHERE status IN ('queued','running','cancel_requested')", (self._timestamp(),),
            )
            return cursor.rowcount

    def acknowledge_unknown(
        self, job_id: str, *, connector_id: str, acknowledge_remote_may_run: bool = False,
    ) -> SecurityScanJob | None:
        """Explicitly release admission without pretending a remote job stopped."""
        if acknowledge_remote_may_run is not True:
            raise ValueError("Explicit acknowledgement of possible remote activity is required")
        return self._update(job_id, connector_id, {"admission_released": 1}, from_statuses={"unknown"})

    def bind_remote_session(
        self, *, connector_id: str, external_id: str, session_id: str, scope_snapshot: list[str],
    ) -> dict[str, Any]:
        _identifier(connector_id, "connector identifier")
        _identifier(session_id, "session identifier")
        _string(external_id, limit=512, label="remote session identifier")
        scope = _scope(scope_snapshot)
        scope_json = _json(scope, max_bytes=_MAX_ARGS_BYTES)
        with self._transaction() as connection:
            existing = connection.execute(
                "SELECT * FROM security_scan_remote_sessions WHERE connector_id=? AND external_id=?",
                (connector_id, external_id),
            ).fetchone()
            if existing is not None:
                if existing["session_id"] != session_id or set(json.loads(existing["scope_json"])) != set(scope):
                    raise RemoteSessionBindingError("Remote session is already bound to a different chat or scope")
            else:
                connection.execute(
                    "INSERT INTO security_scan_remote_sessions(connector_id,external_id,session_id,scope_json,created_at) "
                    "VALUES (?,?,?,?,?)", (connector_id, external_id, session_id, scope_json, self._timestamp()),
                )
        return self.get_remote_session(connector_id=connector_id, external_id=external_id)

    def get_remote_session(self, *, connector_id: str, external_id: str) -> dict[str, Any] | None:
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT * FROM security_scan_remote_sessions WHERE connector_id=? AND external_id=?",
                (connector_id, external_id),
            ).fetchone()
        if row is None:
            return None
        return {
            "connector_id": row["connector_id"], "external_id": row["external_id"],
            "session_id": row["session_id"], "scope_snapshot": json.loads(row["scope_json"]),
            "created_at": row["created_at"],
        }

    def register_cancel_handler(self, connector_id: str, handler: CancelHandler) -> None:
        _identifier(connector_id, "connector identifier")
        if not callable(handler):
            raise ValueError("Remote cancel handler must be callable")
        self._cancel_handlers[connector_id] = handler

    def start(
        self, job_id: str, *, connector_id: str, runner: JobRunner,
        cancel_handler: CancelHandler | None = None,
    ) -> asyncio.Task[None]:
        """Start an admitted job exactly once; callbacks run beyond request lifetime."""
        if self._closing:
            raise JobStateError("Security job service is shutting down")
        if not callable(runner) or (cancel_handler is not None and not callable(cancel_handler)):
            raise ValueError("Security job callbacks must be callable")
        loop = asyncio.get_running_loop()
        existing = self._tasks.get(job_id)
        if existing is not None and not existing.done():
            if self.get(job_id, connector_id=connector_id) is None:
                raise JobStateError("Security job not found")
            return existing
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT * FROM security_scan_jobs WHERE id=? AND connector_id=?", (job_id, connector_id),
            ).fetchone()
            if row is None or row["status"] != "queued":
                raise JobStateError("Only a queued job can be started")
            connection.execute(
                "UPDATE security_scan_jobs SET status='running',updated_at=? WHERE id=? AND connector_id=?",
                (self._timestamp(), job_id, connector_id),
            )
        if cancel_handler is not None:
            self._job_cancel_handlers[job_id] = cancel_handler
        task = loop.create_task(self._execute(job_id, connector_id, runner), name=f"security-scan-{job_id}")
        self._tasks[job_id] = task

        def finished(done: asyncio.Task[None]) -> None:
            if self._tasks.get(job_id) is done:
                self._tasks.pop(job_id, None)
            if not done.cancelled():
                done.exception()

        task.add_done_callback(finished)
        return task

    def _detach(self, task: asyncio.Task[Any]) -> None:
        self._detached_tasks.add(task)

        def finished(done: asyncio.Task[Any]) -> None:
            self._detached_tasks.discard(done)
            if not done.cancelled():
                done.exception()

        task.add_done_callback(finished)

    async def _execute(self, job_id: str, connector_id: str, runner: JobRunner) -> None:
        job = self.get(job_id, connector_id=connector_id)
        if job is None or job.status != "running":
            return
        child: asyncio.Task[Any] | None = None
        try:
            child = asyncio.create_task(runner(job), name=f"security-scan-runner-{job_id}")
            self._runner_tasks[job_id] = child
            async with asyncio.timeout(job.max_job_seconds):
                result = await asyncio.shield(child)
            current = self.get(job_id, connector_id=connector_id)
            if current is not None and current.status == "running":
                if result is not None and not isinstance(result, dict):
                    raise ValueError("Runner result must be an object")
                self.complete(job_id, connector_id=connector_id, result_snapshot=result)
        except TimeoutError:
            await self.cancel(job_id, connector_id=connector_id, reason="job_timeout")
        except asyncio.CancelledError:
            current = self.get(job_id, connector_id=connector_id)
            if current is not None and current.status == "running":
                await self.cancel(job_id, connector_id=connector_id, reason="local_runner_cancelled")
        except Exception:
            # Exception text can contain requests, tokens or target secrets.
            # Uncaught runner failure also cannot prove a remote scan ended.
            await self.cancel(job_id, connector_id=connector_id, reason="runner_failed")
        finally:
            if self._runner_tasks.get(job_id) is child:
                self._runner_tasks.pop(job_id, None)
            current = self.get(job_id, connector_id=connector_id)
            if current is not None and current.status in TERMINAL_STATUSES:
                self._job_cancel_handlers.pop(job_id, None)

    async def _confirmed_remote_stop(self, job: SecurityScanJob) -> bool:
        handler = self._job_cancel_handlers.get(job.id) or self._cancel_handlers.get(job.connector_id)
        if handler is None:
            return False
        try:
            task = asyncio.create_task(handler(job), name=f"security-scan-stop-{job.id}")
        except Exception:
            return False
        try:
            done, _ = await asyncio.wait({task}, timeout=self._cancel_timeout_seconds)
            if task not in done:
                task.cancel()
                self._detach(task)
                return False
            return task.result() is True
        except asyncio.CancelledError:
            task.cancel()
            self._detach(task)
            raise
        except Exception:
            return False

    async def cancel(
        self, job_id: str, *, connector_id: str, reason: str = "user_cancelled",
    ) -> SecurityScanJob | None:
        if not _ERROR_CODE.fullmatch(reason):
            raise ValueError("Cancellation reason must be a machine-readable code")
        async with self._cancel_locks.setdefault(job_id, asyncio.Lock()):
            job = self.get(job_id, connector_id=connector_id)
            if job is None or job.status in TERMINAL_STATUSES:
                return job
            if job.status == "queued":
                return self._update(
                    job_id, connector_id,
                    {"status": "cancelled", "error_code": reason, "admission_released": 1},
                    from_statuses={"queued"},
                )
            job = self._update(
                job_id, connector_id, {"status": "cancel_requested", "error_code": reason},
                from_statuses={"running", "cancel_requested", "unknown"},
            )
            child = self._runner_tasks.get(job_id)
            if child is not None and not child.done():
                child.cancel()
                self._detach(child)
            try:
                confirmed = await self._confirmed_remote_stop(job)
            except asyncio.CancelledError:
                self._update(
                    job_id, connector_id,
                    {"status": "unknown", "error_code": "remote_stop_unconfirmed", "admission_released": 0},
                    from_statuses={"cancel_requested"},
                )
                raise
            return self._update(
                job_id, connector_id,
                {"status": "cancelled" if confirmed else "unknown", "error_code": reason if confirmed else (
                    "remote_stop_unconfirmed" if reason == "user_cancelled" else reason
                ), "remote_stop_confirmed": int(confirmed), "admission_released": int(confirmed)},
                from_statuses={"cancel_requested", "unknown"},
            )

    async def shutdown(self) -> None:
        """Best-effort remote stop; local coroutine cancellation is not confirmation."""
        self._closing = True
        jobs = [(job_id, self.get(job_id, connector_id=connector_id))
                for job_id, connector_id in self._active_job_connectors()]
        await asyncio.gather(*(
            self.cancel(job_id, connector_id=job.connector_id, reason="runtime_shutdown")
            for job_id, job in jobs if job is not None and job.status not in TERMINAL_STATUSES
        ), return_exceptions=True)
        for job_id, job in jobs:
            if job is None:
                continue
            current = self.get(job_id, connector_id=job.connector_id)
            if current is not None and current.status in {"running", "cancel_requested"}:
                self._update(
                    job_id, job.connector_id,
                    {"status": "unknown", "error_code": "runtime_shutdown", "admission_released": 0},
                    from_statuses={"running", "cancel_requested"},
                )
        for task in list(self._tasks.values()):
            if not task.done():
                task.cancel()
                self._detach(task)

    def _active_job_connectors(self) -> list[tuple[str, str]]:
        with self._transaction() as connection:
            rows = connection.execute(
                "SELECT id,connector_id FROM security_scan_jobs "
                "WHERE status IN ('queued','running','cancel_requested') OR (status='unknown' AND admission_released=0)",
            ).fetchall()
        return [(row["id"], row["connector_id"]) for row in rows]

    # Small aliases retain the same atomic behavior for tool integrations.
    create = create_job
    get_job = get
    start_job = start
    recover = recover_interrupted_jobs
