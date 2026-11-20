#!/usr/bin/env python3
"""Run one tenant's ZAP with no public listeners or command-line secrets."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import urllib.request
import ssl


def private_directory(path: Path) -> Path:
    if path.is_symlink() or not path.is_absolute() or path == Path("/"):
        raise ValueError("Scanner state must be a dedicated absolute directory")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not path.is_dir() or path.stat().st_uid != os.getuid():
        raise ValueError("Scanner state must be owned by the scanner user")
    path.chmod(0o700)
    return path


def read_key(path: Path) -> str:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o077:
        raise ValueError("MCP key must be a private regular file (0600 or 0400)")
    key = path.read_text().strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", key):
        raise ValueError("MCP key must contain 32–256 ASCII token characters")
    return key


def ensure_key(path: Path) -> str:
    if not path.exists():
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w") as stream:
            stream.write(secrets.token_urlsafe(48) + "\n")
    return read_key(path)


def configure(root: Path, mcp_port: int, proxy_port: int, key_file: Path | None = None) -> list[str]:
    if mcp_port == proxy_port or not all(1024 <= n <= 65535 for n in (mcp_port, proxy_port)):
        raise ValueError("Scanner ports must be distinct unprivileged ports")
    private_directory(root)
    for name in ("home", "reports"):
        private_directory(root / name)
    # Upstream AbstractParam logs -configfile property values at INFO,
    # including API keys. Configure logging before ZAP reads that file.
    logging = root / "home/log4j2.properties"
    if logging.is_symlink():
        raise ValueError("Refusing symlink log configuration")
    fd = os.open(logging, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as stream:
        stream.write("status=error\nappender.console.type=Console\n"
                     "appender.console.name=Console\nappender.console.layout.type=PatternLayout\n"
                     "appender.console.layout.pattern=%level %logger - %msg%n\n"
                     "rootLogger.level=warn\nrootLogger.appenderRef.console.ref=Console\n"
                     "logger.params.name=org.parosproxy.paros.common.AbstractParam\n"
                     "logger.params.level=warn\n")
    key = read_key(key_file) if key_file else ensure_key(root / "mcp.key")
    api_key = ensure_key(root / "api.key")
    config = root / "zap.properties"
    if config.is_symlink():
        raise ValueError("Refusing symlink configuration")
    fd = os.open(config, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w") as stream:
        stream.write(f"mcp.enabled=true\nmcp.port={mcp_port}\n"
                     f"mcp.securityKeyEnabled=true\nmcp.securityKey={key}\n"
                     "mcp.secureOnly=true\nmcp.recordInHistory=false\n"
                     f"api.disablekey=false\napi.key={api_key}\n"
                     "api.addrs.addr.name=127.0.0.1\napi.addrs.addr.regex=false\n")
    return ["-daemon", "-silent", "-notel", "-loglevel", "WARN", "-dir", str(root / "home"),
            "-host", "127.0.0.1", "-port", str(proxy_port),
            "-configfile", str(config), "-certpubdump", str(root / "ca.pem")]


def healthcheck(root: Path, port: int, key_file: Path | None) -> None:
    key = read_key(key_file or root / "mcp.key")
    request = urllib.request.Request(f"https://127.0.0.1:{port}", method="POST",
                                     data=b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}',
                                     headers={"Authorization": key, "Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=str(root / "ca.pem"))))
    with opener.open(request, timeout=3) as response:
        if response.status != 200:
            raise RuntimeError("ZAP MCP is not ready")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-root", type=Path, default=Path("/scanner"))
    parser.add_argument("--zap-dir", type=Path, default=Path("/opt/zap"))
    parser.add_argument("--mcp-port", type=int, default=8282)
    parser.add_argument("--proxy-port", type=int, default=8081)
    parser.add_argument("--key-file", type=Path)
    parser.add_argument("--healthcheck", action="store_true")
    args = parser.parse_args()
    if args.healthcheck:
        healthcheck(args.state_root, args.mcp_port, args.key_file)
        return
    os.umask(0o077)
    java = shutil.which("java")
    if not java:
        raise RuntimeError("Java 17 or newer is required")
    # A scanner must not adopt the operator desktop's JVM/proxy options. In
    # particular SOCKS remote-DNS plus a loopback DIRECT bypass can cause
    # UnknownHostException even for literal 127.0.0.1 targets.
    for name in ("_JAVA_OPTIONS", "JAVA_TOOL_OPTIONS", "JDK_JAVA_OPTIONS"):
        os.environ.pop(name, None)
    command = [java, "-Xmx768m", "-Djava.awt.headless=true", "-Djava.net.useSystemProxies=false",
               "-DsocksProxyHost=", "-DsocksProxyPort=", "-Dhttp.proxyHost=", "-Dhttps.proxyHost=",
               "-jar", str(args.zap_dir / "zap-2.17.0.jar"), "-installdir", str(args.zap_dir),
               *configure(args.state_root, args.mcp_port, args.proxy_port, args.key_file)]
    os.execv(command[0], command)


if __name__ == "__main__":
    main()
