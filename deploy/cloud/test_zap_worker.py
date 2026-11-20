"""Policy regression tests; these are separate from real ZAP acceptance."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest


ROOT = Path(__file__).resolve().parent


def module(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), ROOT / (name + ".py"))
    value = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(value)
    return value


worker = module("zap-worker")
prepare = module("prepare-zap")


class ScannerPolicyTests(unittest.TestCase):
    def test_tls_key_loopback_silent_and_persistent_private_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "scanner"
            args = worker.configure(root, 8282, 8081)
            key = (root / "mcp.key").read_text()
            self.assertNotIn(key.strip(), " ".join(args))
            self.assertEqual(args[args.index("-host") + 1], "127.0.0.1")
            self.assertIn("-silent", args)
            self.assertIn("-notel", args)
            self.assertEqual((root / "zap.properties").stat().st_mode & 0o777, 0o600)
            properties = dict(x.split("=", 1) for x in (root / "zap.properties").read_text().splitlines())
            self.assertEqual(properties["mcp.secureOnly"], "true")
            self.assertEqual(properties["mcp.securityKeyEnabled"], "true")
            self.assertEqual(properties["api.disablekey"], "false")
            worker.configure(root, 8282, 8081)
            self.assertEqual((root / "mcp.key").read_text(), key)

    def test_tenants_get_independent_keys_and_report_directories(self):
        with tempfile.TemporaryDirectory() as tmp:
            roots = [Path(tmp) / "a", Path(tmp) / "b"]
            for root in roots:
                worker.configure(root, 8282, 8081)
            self.assertNotEqual((roots[0] / "mcp.key").read_text(), (roots[1] / "mcp.key").read_text())
            self.assertNotEqual((roots[0] / "reports").stat().st_ino, (roots[1] / "reports").stat().st_ino)

    def test_public_or_injectable_keys_and_symlinks_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            key = root / "key"
            key.write_text("a" * 40)
            key.chmod(0o644)
            with self.assertRaises(ValueError):
                worker.read_key(key)
            key.chmod(0o600)
            key.write_text("a" * 40 + "\nmcp.secureOnly=false")
            with self.assertRaises(ValueError):
                worker.read_key(key)
            key.write_text("a" * 40)
            alias = root / "alias"
            alias.symlink_to(key)
            with self.assertRaises(ValueError):
                worker.read_key(alias)
            state = root / "state"
            state.symlink_to(root, target_is_directory=True)
            with self.assertRaises(ValueError):
                worker.configure(state, 8282, 8081)

    def test_same_or_privileged_ports_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            for mcp, proxy in ((8282, 8282), (80, 8081), (8282, 65536)):
                with self.assertRaises(ValueError):
                    worker.configure(Path(tmp) / "state", mcp, proxy)

    def test_utf8_patch_is_narrow_and_fails_closed_on_drift(self):
        old = ("            String requestBody = msg.getRequestBody().toString();\n"
               "        msg.getResponseHeader().setContentLength(body.length());")
        patched = prepare.patched_source(old)
        self.assertIn("getBytes(), StandardCharsets.UTF_8", patched)
        self.assertIn("setContentLength(msg.getResponseBody().length())", patched)
        with self.assertRaises(ValueError):
            prepare.patched_source(patched)

    def test_all_upstream_downloads_are_https_hash_pinned(self):
        pins = json.loads((ROOT / "zap-sources.json").read_text())
        self.assertEqual(len(pins["artifacts"]), 6)
        self.assertIn("@sha256:", pins["java_base"])
        for artifact in pins["artifacts"]:
            self.assertTrue(artifact["url"].startswith(("https://github.com/zaproxy/", "https://raw.githubusercontent.com/zaproxy/")))
            self.assertRegex(artifact["sha256"], r"^[0-9a-f]{64}$")

    def test_preparation_refuses_tampered_cache_without_installing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = root / "cache"
            cache.mkdir()
            (cache / "ZAP_2.17.0_Linux.tar.gz").write_bytes(b"tampered source")
            with self.assertRaisesRegex(ValueError, "Cached source digest mismatch"):
                prepare.prepare(cache, root / "destination", "not-invoked")
            self.assertFalse((root / "destination").exists())

    def test_preparation_never_overwrites_existing_scanner(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            destination = root / "scanner"
            destination.mkdir()
            sentinel = destination / "existing-session"
            sentinel.write_text("preserved")
            with self.assertRaisesRegex(ValueError, "Destination must not exist"):
                prepare.prepare(root / "cache", destination, "not-invoked")
            self.assertEqual(sentinel.read_text(), "preserved")


if __name__ == "__main__":
    unittest.main()
