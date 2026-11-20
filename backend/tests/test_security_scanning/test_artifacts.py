"""Real filesystem report import boundaries; no scanner service is simulated."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import threading

import pytest

from app.security_scanning import artifacts


def report_bytes():
    return json.dumps({
        "@programName": "ZAP", "insights": [{"private": "old-insight-marker"}],
        "sequences": [{"private": "old-sequence-marker"}],
        "site": [
            {"@name": "https://approved.example", "alerts": [
                {"name": "Current finding", "desc": "<script>alert('finding')</script>", "count": "99",
                 "instances": [{"uri": uri} for uri in (
                    "https://approved.example/app", "https://approved.example/app/child?x=1",
                    "https://approved.example/application", "https://approved.example/",
                    "https://approved.example:8443/app", "https://old.example/app",
                 )]},
                {"name": "Sibling only", "instances": [{"uri": "https://approved.example/elsewhere"}]},
                {"name": "No URI", "instances": [{"method": "GET"}, {"uri": "file:///private/secret"}]},
            ]},
            {"@name": "https://old.example", "alerts": [
                {"name": "Old target only", "instances": [{"uri": "https://old.example/app"}]},
            ]},
        ],
    }).encode()


@pytest.fixture
def roots(tmp_path, monkeypatch):
    source, workspace = tmp_path / "scanner", tmp_path / "workspace"
    source.mkdir()
    workspace.mkdir()
    monkeypatch.setenv("SUXIAOYOU_ZAP_REPORT_ROOT", str(source))
    return source, workspace


def test_mount_configuration_is_required_before_read(monkeypatch):
    monkeypatch.delenv("SUXIAOYOU_ZAP_REPORT_ROOT", raising=False)
    with pytest.raises(ValueError, match="security_report_mount_required"):
        artifacts.read_zap_report("zap-test.json")


@pytest.mark.parametrize("basename", ["../secret.json", "/tmp/secret.json", "a/b.json", "a\\b.json", "..", "中文.json"])
def test_source_basename_rejects_traversal_and_non_generated_names(roots, basename):
    with pytest.raises(ValueError, match="security_report_invalid"):
        artifacts.read_zap_report(basename)


def test_report_source_and_mount_symlinks_are_not_followed(roots, tmp_path, monkeypatch):
    source, _ = roots
    private = tmp_path / "private.json"
    private.write_text("private source")
    (source / "zap-link.json").symlink_to(private)
    with pytest.raises(OSError):
        artifacts.read_zap_report("zap-link.json")
    alias = tmp_path / "scanner-alias"
    alias.symlink_to(source, target_is_directory=True)
    monkeypatch.setenv("SUXIAOYOU_ZAP_REPORT_ROOT", str(alias))
    with pytest.raises(OSError):
        artifacts.read_zap_report("zap-link.json")
    assert private.read_text() == "private source"


@pytest.mark.parametrize("kind", ["empty", "oversize", "directory", "fifo"])
def test_invalid_and_nonregular_report_sources_are_rejected(roots, kind):
    source, _ = roots
    path = source / "zap-source.json"
    fifo = None
    if kind == "empty":
        path.write_bytes(b"")
    elif kind == "oversize":
        with path.open("wb") as stream:
            stream.seek(artifacts.MAX_REPORT_BYTES)
            stream.write(b"x")
    elif kind == "directory":
        path.mkdir()
    else:
        os.mkfifo(path)
        # Hold both ends locally so a regular-file policy check cannot block.
        fifo = os.open(path, os.O_RDWR | os.O_NONBLOCK)
    try:
        with pytest.raises((ValueError, OSError)):
            artifacts.read_zap_report(path.name)
    finally:
        if fifo is not None:
            os.close(fifo)


def test_scoped_projection_removes_siblings_wrong_ports_old_sites_and_globals():
    result = artifacts.scoped_zap_report(report_bytes(), ["https://approved.example/app"], title="Current scope")
    assert set(result) == {"title", "generator", "sites"}
    assert result["title"] == "Current scope"
    assert len(result["sites"]) == 1
    alerts = result["sites"][0]["alerts"]
    assert len(alerts) == 1
    assert alerts[0]["count"] == "2"
    assert [item["uri"] for item in alerts[0]["instances"]] == [
        "https://approved.example/app", "https://approved.example/app/child?x=1",
    ]
    encoded = json.dumps(result)
    for absent in ("application", "8443", "old.example", "Old target only", "Sibling only", "No URI",
                   "insights", "sequences", "old-insight-marker", "old-sequence-marker"):
        assert absent not in encoded


def test_fifo_without_writer_is_rejected_without_blocking(roots):
    source, _ = roots
    fifo = source / "zap-fifo.json"
    os.mkfifo(fifo)
    finished = threading.Event()
    errors = []

    def read():
        try:
            artifacts.read_zap_report(fifo.name)
        except Exception as exc:
            errors.append(exc)
        finally:
            finished.set()

    thread = threading.Thread(target=read, daemon=True)
    thread.start()
    returned_without_writer = finished.wait(0.25)
    if not returned_without_writer:
        # Recover a regressed blocking reader so the test itself never leaks
        # a blocked worker or stalls the rest of the regression suite.
        writer = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
        os.close(writer)
    thread.join(timeout=1)
    assert returned_without_writer, "Report read blocked opening an untrusted FIFO"
    assert len(errors) == 1 and isinstance(errors[0], ValueError)


def test_origin_root_scope_keeps_own_paths_but_never_alternate_port_or_host():
    result = artifacts.scoped_zap_report(report_bytes(), ["https://approved.example"])
    urls = [instance["uri"] for site in result["sites"] for alert in site["alerts"] for instance in alert["instances"]]
    assert "https://approved.example/" in urls
    assert "https://approved.example/application" in urls
    assert "https://approved.example/elsewhere" in urls
    assert all(":8443" not in url and "old.example" not in url for url in urls)
    assert artifacts.scoped_zap_report(report_bytes(), [])["sites"] == []


@pytest.mark.parametrize("value", [[], {}, {"site": {}}, {"site": None}])
def test_malformed_report_container_is_rejected(value):
    with pytest.raises(ValueError, match="security_report_invalid"):
        artifacts.scoped_zap_report(json.dumps(value).encode(), ["https://approved.example"])


def test_json_import_is_private_scoped_and_omits_global_sections(roots):
    source, workspace = roots
    (source / "zap-current.json").write_bytes(report_bytes())
    imported = artifacts.import_zap_report(str(workspace), "zap-current.json", scopes=["https://approved.example/app"])
    path = Path(imported["path"])
    assert path == workspace / "security-reports/zap-current.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert imported["mime_type"] == "application/json"
    data = json.loads(path.read_bytes())
    assert set(data) == {"title", "generator", "sites"}
    assert data["sites"][0]["alerts"][0]["count"] == "2"
    with pytest.raises(FileExistsError):
        artifacts.import_zap_report(str(workspace), "zap-current.json", scopes=["https://approved.example/app"])


def test_html_import_escapes_title_and_evidence_and_sets_restrictive_csp(roots):
    source, workspace = roots
    (source / "zap-current.html").write_bytes(report_bytes())
    imported = artifacts.import_zap_report(str(workspace), "zap-current.html",
        scopes=["https://approved.example/app"], title='<script>alert("title")</script>')
    output = Path(imported["path"]).read_text()
    assert 'http-equiv="Content-Security-Policy"' in output
    assert "default-src 'none'; style-src 'unsafe-inline'" in output
    assert "<script>" not in output
    assert "&lt;script&gt;" in output
    assert "alert(&quot;title&quot;)" in output
    assert "old.example" not in output
    assert "old-insight-marker" not in output and "old-sequence-marker" not in output
    assert stat.S_IMODE(Path(imported["path"]).stat().st_mode) == 0o600


def test_workspace_report_directory_symlink_cannot_redirect_delivery(roots, tmp_path):
    source, workspace = roots
    outside = tmp_path / "outside"
    outside.mkdir()
    (workspace / "security-reports").symlink_to(outside, target_is_directory=True)
    (source / "zap-current.json").write_bytes(report_bytes())
    with pytest.raises(OSError):
        artifacts.import_zap_report(str(workspace), "zap-current.json", scopes=["https://approved.example/app"])
    assert list(outside.iterdir()) == []
