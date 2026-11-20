"""Import scanner output as ordinary, previewable session deliverables.

Only code-generated basenames are read from a deployment-owned report root.
Remote filesystem paths and download URLs are never trusted as local files.
"""
from __future__ import annotations

import mimetypes
import html
import json
import os
from pathlib import Path
import re
import stat
import uuid

from app.connector.security_integrations import target_in_scope

MAX_REPORT_BYTES = 25 * 1024 * 1024
_SUFFIXES = {".html", ".json", ".md", ".csv", ".pdf", ".docx", ".txt"}
_BASENAME = re.compile(r"^[a-zA-Z0-9_-]{1,100}\.(?:html|json|md|csv|pdf|docx|txt)$")


def _write(workspace: str, name: str, content: bytes) -> dict:
    if not workspace or len(content) > MAX_REPORT_BYTES or not _BASENAME.fullmatch(name):
        raise ValueError("security_report_invalid")
    base = Path(workspace).resolve(strict=True)
    if not base.is_dir():
        raise ValueError("security_workspace_required")
    parent = os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    directory = None
    try:
        try:
            os.mkdir("security-reports", mode=0o700, dir_fd=parent)
        except FileExistsError:
            pass
        directory = os.open("security-reports", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        descriptor = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o600, dir_fd=directory)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
        except BaseException:
            os.unlink(name, dir_fd=directory)
            raise
    finally:
        if directory is not None:
            os.close(directory)
        os.close(parent)
    return {"path": str(base / "security-reports" / name), "name": name,
            "mime_type": mimetypes.guess_type(name)[0] or "application/octet-stream"}


def read_zap_report(basename: str) -> bytes:
    if not _BASENAME.fullmatch(basename):
        raise ValueError("security_report_invalid")
    root = os.environ.get("SUXIAOYOU_ZAP_REPORT_ROOT")
    if not root:
        raise ValueError("security_report_mount_required")
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        descriptor = os.open(basename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_REPORT_BYTES:
                raise ValueError("security_report_invalid")
            content = stream.read(MAX_REPORT_BYTES + 1)
    finally:
        os.close(directory)
    return content


def scoped_zap_report(content: bytes, scopes: list[str], *, title: str = "ZAP report") -> dict:
    """Project global ZAP output onto current server-owned target boundaries.

    Insights, sequences and unscoped global records are intentionally omitted.
    Each finding needs an instance URI in scope; origin-wide counts cannot
    disclose findings from sibling paths or previously authorized targets.
    """
    report = json.loads(content)
    if not isinstance(report, dict) or not isinstance(report.get("site"), list):
        raise ValueError("security_report_invalid")
    result = {"title": title, "generator": "ZAP", "sites": []}
    for site in report["site"]:
        alerts = []
        for alert in site.get("alerts", []):
            instances = []
            for instance in alert.get("instances", []):
                try:
                    permitted = target_in_scope(instance.get("uri", ""), scopes)
                except (ValueError, UnicodeError):
                    permitted = False
                if permitted:
                    instances.append(instance)
            if instances:
                alerts.append({**alert, "instances": instances, "count": str(len(instances))})
        if alerts:
            result["sites"].append({"origin": site.get("@name", ""), "alerts": alerts})
    return result


def import_zap_report(workspace: str, basename: str, *, scopes: list[str], title: str = "ZAP report") -> dict:
    report = scoped_zap_report(read_zap_report(basename), scopes, title=title)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if basename.endswith(".html"):
        text = ('<!doctype html><html><head><meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width,initial-scale=1">'
                '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'">'
                '<title>' + html.escape(title) + '</title><style>'
                'body{font:15px/1.7 system-ui,sans-serif;color:#20242b;background:#f6f7f9;'
                'max-width:960px;margin:48px auto;padding:24px}h1{font-size:24px}pre{white-space:pre-wrap;'
                'overflow-wrap:anywhere;background:white;padding:24px;border-radius:16px}'
                '</style></head><body><h1>' + html.escape(title) + '</h1><pre>' + html.escape(text) + '</pre></body></html>')
    return _write(workspace, basename, text.encode("utf-8"))


def import_inline_report(workspace: str, content: str, suffix: str) -> dict:
    if suffix not in _SUFFIXES or not isinstance(content, str) or not content:
        raise ValueError("security_report_invalid")
    return _write(workspace, f"pencheff-{uuid.uuid4().hex}{suffix}", content.encode("utf-8"))


async def register_deliverable(session_factory, session_id: str, artifact: dict, tool_id: str) -> None:
    from sqlalchemy import select
    from app.models.session_file import SessionFile

    async with session_factory() as db:
        async with db.begin():
            found = await db.scalar(select(SessionFile).where(
                SessionFile.session_id == session_id,
                SessionFile.file_path == artifact["path"],
            ).limit(1))
            if found is None:
                db.add(SessionFile(session_id=session_id, file_path=artifact["path"],
                                   file_name=artifact["name"], tool_id=tool_id, file_type="deliverable"))
            else:
                found.file_type = "deliverable"
