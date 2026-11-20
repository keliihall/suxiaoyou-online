#!/usr/bin/env python3
"""Build a pinned ZAP tree. Downloads occur only during image preparation."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import zipfile


ROOT = Path(__file__).resolve().parent


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def patched_source(source: str) -> str:
    changes = {
        "            String requestBody = msg.getRequestBody().toString();":
        "            String requestBody =\n                    new String(msg.getRequestBody().getBytes(), StandardCharsets.UTF_8);",
        "        msg.getResponseHeader().setContentLength(body.length());":
        "        msg.getResponseHeader().setContentLength(msg.getResponseBody().length());",
    }
    for old, new in changes.items():
        if source.count(old) != 1:
            raise ValueError("Unexpected upstream UTF-8 patch source")
        source = source.replace(old, new)
    return source


def prepare(cache: Path, destination: Path, javac: str) -> dict:
    manifest = json.loads((ROOT / "zap-sources.json").read_text())
    cache.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        raise ValueError("Destination must not exist; do not overwrite a running scanner")
    for artifact in manifest["artifacts"]:
        path = cache / artifact["name"]
        if not path.exists():
            temporary = path.with_suffix(path.suffix + ".part")
            subprocess.run(["curl", "--fail", "--location", "--silent", "--show-error",
                            "--proto", "=https", "--tlsv1.2", "--output", str(temporary),
                            artifact["url"]], check=True)
            if digest(temporary) != artifact["sha256"]:
                temporary.unlink()
                raise ValueError("Downloaded source digest mismatch: " + artifact["name"])
            temporary.replace(path)
        if digest(path) != artifact["sha256"]:
            raise ValueError("Cached source digest mismatch: " + artifact["name"])
    with tempfile.TemporaryDirectory(prefix="sxy-zap-build-") as temporary:
        build = Path(temporary)
        with tarfile.open(cache / manifest["artifacts"][0]["name"]) as archive:
            for member in archive.getmembers():
                if (member.name.startswith("/") or ".." in Path(member.name).parts
                        or member.issym() or member.islnk()):
                    raise ValueError("Unsafe ZAP archive entry")
            archive.extractall(build, filter="data")
        tree = build / ("ZAP_" + manifest["zap_version"])
        plugin = tree / "plugin"
        for pattern in ("automation-*.zap", "reports-*.zap", "spider-release-*.zap"):
            for old in plugin.glob(pattern):
                old.unlink()
        for artifact in manifest["artifacts"]:
            if artifact["name"].endswith(".zap"):
                shutil.copyfile(cache / artifact["name"], plugin / artifact["name"])
        source = patched_source((cache / "McpHttpMessageHandler.java").read_text())
        source_path = build / "McpHttpMessageHandler.java"
        source_path.write_text(source)
        if digest(source_path) != manifest["utf8_patch"]["patched_source_sha256"]:
            raise ValueError("Patched source does not match reviewed upstream commit")
        classes = build / "classes"
        classes.mkdir()
        classpath = ":".join(str(p) for p in [*tree.glob("*.jar"), *tree.glob("lib/*.jar"),
                                             *plugin.glob("*.zap")])
        subprocess.run([javac, "--release", "17", "-encoding", "UTF-8", "-proc:none", "-cp",
                        classpath, "-d", str(classes), str(source_path)], check=True)
        class_name = "org/zaproxy/addon/mcp/McpHttpMessageHandler.class"
        addon = plugin / "mcp-alpha-0.4.0.zap"
        rewritten = build / "patched.zap"
        with zipfile.ZipFile(addon) as original, zipfile.ZipFile(rewritten, "w") as output:
            for entry in original.infolist():
                content = ((classes / class_name).read_bytes() if entry.filename == class_name
                           else original.read(entry.filename))
                output.writestr(entry, content)
        shutil.copyfile(rewritten, addon)
        descriptor = {"zap_version": manifest["zap_version"],
                      "mcp_version": manifest["mcp_version"], "sources": manifest,
                      "patched_addon_sha256": digest(addon),
                      "compiler": subprocess.check_output([javac, "-version"], text=True).strip()}
        (tree / "scanner-build.json").write_text(json.dumps(descriptor, indent=2) + "\n")
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(tree, destination)
    return descriptor


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--javac", default="javac")
    args = parser.parse_args()
    result = prepare(args.cache.resolve(), args.destination.resolve(), args.javac)
    print(json.dumps({"prepared": True, "zap_version": result["zap_version"],
                      "mcp_version": result["mcp_version"],
                      "patched_addon_sha256": result["patched_addon_sha256"]}))


if __name__ == "__main__":
    main()
