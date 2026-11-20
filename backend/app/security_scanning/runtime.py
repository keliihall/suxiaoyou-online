"""Per-engine security job service binding (one private engine per cloud user)."""
from __future__ import annotations

_service = None


def set_job_service(service) -> None:
    global _service
    _service = service


def get_job_service():
    if _service is None:
        raise RuntimeError("security_jobs_unavailable")
    return _service
