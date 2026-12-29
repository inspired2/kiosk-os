"""Exercise last-good remote configuration across independent loader processes.

The fast cases use a curl fixture for transport failures and oversized bodies.
The HTTP cases exercise the production curl invocation against a loopback server.
No privileged filesystem paths or physical devices are touched.
"""

import errno
import contextlib
import http.server
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/kiosk-config-cache.py"
MAX_CONFIG_BYTES = 1024 * 1024
MAX_CACHE_BYTES = 4 * MAX_CONFIG_BYTES


class ConfigCacheFixture:
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="kiosk-config-cache-test-")
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.runtime = self.base / "runtime"
        self.runtime.mkdir(mode=0o700)
        self.config = self.runtime / "config"
        self.pending = self.runtime / "cache-stage" / "pending.json"
        self.cache_dir = self.base / "persistent" / "remote-config"
        self.cache = self.cache_dir / "last-good.json"
        self.remote_url = "https://config.example/kiosk.conf?token=kiosk-private-token"
        self.remote_body = self.base / "remote.conf"
        self.curl_report = self.base / "curl-arguments.json"
        self.curl = self.base / "curl-fixture"
        self.curl.write_text(f"#!{sys.executable}\n" + textwrap.dedent(r'''
            import json
            import os
            from pathlib import Path
            import sys

            arguments = sys.argv[1:]
            Path(os.environ["KIOSK_TEST_CURL_REPORT"]).write_text(json.dumps(arguments))
            output_flag = "-o" if "-o" in arguments else "--output"
            output = arguments[arguments.index(output_flag) + 1]
            Path(output).write_bytes(Path(os.environ["KIOSK_TEST_REMOTE_BODY"]).read_bytes())
            raise SystemExit(int(os.environ.get("KIOSK_TEST_CURL_STATUS", "0")))
        '''))
        self.curl.chmod(0o700)
        self.remote_text = (
            "homepage=https://remote.example/?order=1&mode=kiosk\n"
            "browser_mode=fullscreen\n"
            "admin_ssh=yes\n"
            "admin_ssh_key=ssh-ed25519 AAAATESTKEYONE first-admin\n"
            "admin_ssh_key=ssh-ed25519 AAAATESTKEYTWO second-admin\n"
            "wifi_password=kiosk-private-password\n"
            "future_setting=planned-value\n"
        )
        self.write_local()
        self.remote_body.write_text(self.remote_text)

    def local_text(self, *, url=None, diagnostics="yes"):
        lines = [
            "connection=wired",
            "homepage=https://local.example",
            "auto_install=no",
            f"boot_diagnostics={diagnostics}",
        ]
        if url is not False:
            lines.append(f"kiosk_config={self.remote_url if url is None else url}")
        return "\n".join(lines) + "\n"

    def write_local(self, **kwargs):
        self.config.write_text(self.local_text(**kwargs))
        self.config.chmod(0o600)

    def select(self, *, status=0, curl=None):
        return subprocess.run(
            [sys.executable, str(SCRIPT), "select", "--config", str(self.config),
             "--curl", str(curl or self.curl), "--cache-dir", str(self.cache_dir),
             "--pending", str(self.pending)],
            env=os.environ | {
                "KIOSK_TEST_CURL_REPORT": str(self.curl_report),
                "KIOSK_TEST_REMOTE_BODY": str(self.remote_body),
                "KIOSK_TEST_CURL_STATUS": str(status),
                "NO_PROXY": "127.0.0.1,localhost",
                "no_proxy": "127.0.0.1,localhost",
            },
            capture_output=True, text=True, timeout=10,
        )

    def commit(self):
        return subprocess.run(
            [sys.executable, str(SCRIPT), "commit", "--cache-dir", str(self.cache_dir),
             "--pending", str(self.pending)],
            capture_output=True, text=True, timeout=10,
        )

    def assert_success(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for secret in (self.remote_url, "kiosk-private-token", "kiosk-private-password",
                       "AAAATESTKEYONE", "AAAATESTKEYTWO"):
            self.assertNotIn(secret, result.stdout + result.stderr)

    def assert_effective_homepage(self, value):
        self.assertIn(f"homepage={value}", self.config.read_text().splitlines())

    def seed_cache(self, *, url=None, config=None):
        self.cache_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        record = {
            "version": 1,
            "url": self.remote_url if url is None else url,
            "config": self.remote_text if config is None else config,
        }
        self.cache.write_text(json.dumps(record, ensure_ascii=False))
        self.cache.chmod(0o600)
        return self.cache.read_bytes()

    def fresh_boot(self, **local_kwargs):
        """Discard every runtime/effective file while keeping the persistent store."""
        shutil.rmtree(self.runtime)
        self.runtime.mkdir(mode=0o700)
        self.write_local(**local_kwargs)


class ConfigCache(ConfigCacheFixture, unittest.TestCase):
    def test_quoted_local_bootstrap_url_keeps_existing_configuration_compatibility(self):
        for quote in ("'", '"'):
            with self.subTest(quote=quote):
                self.write_local(url=quote + self.remote_url + quote)
                self.assert_success(self.select())
                self.assert_success(self.commit())
                self.assertEqual(json.loads(self.cache.read_text())["url"], self.remote_url)
                self.assertIn(f"kiosk_config={self.remote_url}", self.config.read_text().splitlines())

    def test_remote_is_applied_but_not_promoted_until_commit(self):
        previous = self.seed_cache(config="homepage=https://previous.example\n")
        result = self.select()
        self.assert_success(result)
        self.assert_effective_homepage("https://remote.example/?order=1&mode=kiosk")
        self.assertEqual(self.cache.read_bytes(), previous)
        self.assertTrue(self.pending.is_file())
        self.assertEqual(stat.S_IMODE(self.pending.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.pending.parent.stat().st_mode), 0o700)

        self.assert_success(self.commit())
        record = json.loads(self.cache.read_text())
        self.assertEqual(record["version"], 1)
        self.assertEqual(record["url"], self.remote_url)
        self.assertIn("homepage=https://remote.example/?order=1&mode=kiosk",
                      record["config"].splitlines())
        self.assertFalse(self.pending.exists())
        self.assertEqual(stat.S_IMODE(self.cache.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.cache_dir.stat().st_mode), 0o700)

    def test_first_success_creates_private_persistent_cache_only_after_commit(self):
        self.assert_success(self.select())
        self.assertFalse(self.cache.exists())
        self.assert_success(self.commit())
        self.assertTrue(self.cache.is_file())
        self.assertEqual(stat.S_IMODE(self.cache.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.cache_dir.stat().st_mode), 0o700)

    def test_failed_or_partial_fetch_after_fresh_boot_uses_committed_cache(self):
        self.assert_success(self.select())
        self.assert_success(self.commit())
        previous = self.cache.read_bytes()
        for status in (6, 7, 18, 22, 28):
            with self.subTest(curl_status=status):
                self.fresh_boot(diagnostics="no")
                # Even a complete-looking partial file must not be used when curl fails.
                self.remote_body.write_text("homepage=https://uncommitted.example\n")
                self.assert_success(self.select(status=status))
                self.assert_effective_homepage("https://remote.example/?order=1&mode=kiosk")
                effective = self.config.read_text().splitlines()
                self.assertIn("boot_diagnostics=no", effective)
                self.assertIn(f"kiosk_config={self.remote_url}", effective)
                self.assertFalse(any(line.startswith("auto_install=") for line in effective))
                self.assertEqual(self.cache.read_bytes(), previous)
                self.assertFalse(self.pending.exists())

    def test_no_cache_and_failed_fetch_keeps_local_bytes_unchanged(self):
        original = self.config.read_bytes()
        self.assert_success(self.select(status=28))
        self.assertEqual(self.config.read_bytes(), original)
        self.assertFalse(self.cache.exists())
        self.assertFalse(self.pending.exists())

    def test_local_controls_override_remote_and_never_enter_cached_payload(self):
        self.remote_body.write_text(self.remote_text +
                                    "auto_install=yes\n"
                                    "kiosk_config=https://untrusted-redirect.example\n"
                                    "boot_diagnostics=no\n")
        self.assert_success(self.select())
        effective = self.config.read_text().splitlines()
        self.assertIn("boot_diagnostics=yes", effective)
        self.assertIn(f"kiosk_config={self.remote_url}", effective)
        self.assertFalse(any(line.startswith("auto_install=") for line in effective))
        self.assertEqual(sum(line.startswith("kiosk_config=") for line in effective), 1)
        self.assertEqual(sum(line.startswith("boot_diagnostics=") for line in effective), 1)
        self.assert_success(self.commit())
        cached_lines = json.loads(self.cache.read_text())["config"].splitlines()
        for key in ("auto_install", "kiosk_config", "boot_diagnostics"):
            self.assertFalse(any(line.startswith(key + "=") for line in cached_lines))

    def test_repeated_ssh_keys_unknown_settings_and_cyrillic_values_survive(self):
        self.remote_body.write_bytes((self.remote_text +
                                     "wallpaper=Тест с русскими буквами\n")
                                    .replace("\n", "\r\n").encode("utf-8"))
        self.assert_success(self.select())
        self.assert_success(self.commit())
        self.fresh_boot()
        self.assert_success(self.select(status=7))
        lines = self.config.read_text().splitlines()
        keys = [line for line in lines if line.startswith("admin_ssh_key=")]
        self.assertEqual(keys, [
            "admin_ssh_key=ssh-ed25519 AAAATESTKEYONE first-admin",
            "admin_ssh_key=ssh-ed25519 AAAATESTKEYTWO second-admin",
        ])
        self.assertIn("future_setting=planned-value", lines)
        self.assertIn("wallpaper=Тест с русскими буквами", lines)

    def test_invalid_successful_downloads_cannot_replace_good_cache(self):
        previous = self.seed_cache()
        invalid_bodies = {
            "empty": b"",
            "whitespace": b" \t\r\n",
            "comments only": b"# configuration is temporarily unavailable\n",
            "HTML": b"<!doctype html><html><body>Proxy error</body></html>\n",
            "JSON": b'{"homepage":"https://wrong-format.example"}\n',
            "missing homepage": b"browser_mode=fullscreen\n",
            "empty homepage": b"homepage=\nbrowser_mode=fullscreen\n",
            "malformed line": b"homepage=https://new.example\nnot an assignment\n",
            "invalid UTF-8": b"homepage=https://new.example\nwallpaper=\xff\xfe\n",
            "NUL": b"homepage=https://new.example\x00\n",
            "duplicate singleton": b"homepage=https://one.example\nhomepage=https://two.example\n",
            "duplicate setting": b"homepage=https://one.example\nbrowser_mode=kiosk\nbrowser_mode=fullscreen\n",
            "too large": b"homepage=https://new.example\n#" + b"x" * MAX_CONFIG_BYTES,
        }
        for name, body in invalid_bodies.items():
            with self.subTest(response=name):
                self.fresh_boot()
                self.remote_body.write_bytes(body)
                self.assert_success(self.select())
                self.assert_effective_homepage("https://remote.example/?order=1&mode=kiosk")
                self.assertEqual(self.cache.read_bytes(), previous)
                self.assertFalse(self.pending.exists())

    def test_invalid_response_without_cache_preserves_local_config(self):
        original = self.config.read_bytes()
        self.remote_body.write_bytes(b"<html>Login required</html>\n")
        self.assert_success(self.select())
        self.assertEqual(self.config.read_bytes(), original)
        self.assertFalse(self.pending.exists())

    def test_changed_url_never_reuses_previous_sources_cache(self):
        previous = self.seed_cache()
        self.write_local(url="https://different.example/kiosk.conf")
        original = self.config.read_bytes()
        self.assert_success(self.select(status=7))
        self.assertEqual(self.config.read_bytes(), original)
        self.assertEqual(self.cache.read_bytes(), previous)
        self.assertFalse(self.pending.exists())

    def test_removing_remote_url_uses_local_config_without_a_request(self):
        previous = self.seed_cache()
        self.write_local(url=False)
        original = self.config.read_bytes()
        self.assert_success(self.select(status=0))
        self.assertEqual(self.config.read_bytes(), original)
        self.assertEqual(self.cache.read_bytes(), previous)
        self.assertFalse(self.curl_report.exists())
        self.assertFalse(self.pending.exists())

    def test_corrupt_or_unrecognized_cache_falls_back_to_local(self):
        self.seed_cache()
        invalid_records = [
            b"{\"version\":1,",
            b"not JSON",
            json.dumps({"version": 2, "url": self.remote_url,
                        "config": self.remote_text}).encode(),
            json.dumps({"version": 1, "url": self.remote_url,
                        "config": ["not a string"]}).encode(),
            json.dumps({"version": 1, "url": self.remote_url,
                        "config": "homepage=\n"}).encode(),
            json.dumps({"version": 1, "config": self.remote_text}).encode(),
            b"x" * (MAX_CACHE_BYTES + 1),
        ]
        for number, content in enumerate(invalid_records):
            with self.subTest(cache=number):
                self.fresh_boot()
                self.cache.write_bytes(content)
                original = self.config.read_bytes()
                self.assert_success(self.select(status=7))
                self.assertEqual(self.config.read_bytes(), original)
                self.assertEqual(self.cache.read_bytes(), content)
                self.assertFalse(self.pending.exists())

    def test_uncommitted_candidate_is_not_a_last_good_configuration(self):
        previous = self.seed_cache(config="homepage=https://previous.example\n")
        self.assert_success(self.select())
        self.assertTrue(self.pending.exists())
        self.assertEqual(self.cache.read_bytes(), previous)
        self.fresh_boot()
        self.assert_success(self.select(status=7))
        self.assert_effective_homepage("https://previous.example")
        self.assertEqual(self.cache.read_bytes(), previous)

    def test_retry_clears_an_interrupted_candidate_before_a_failed_fetch(self):
        previous = self.seed_cache(config="homepage=https://previous.example\n")
        self.assert_success(self.select())
        self.assertTrue(self.pending.exists())
        # A service retry can retain /run even though a full reboot does not.
        self.write_local()
        self.assert_success(self.select(status=28))
        self.assert_effective_homepage("https://previous.example")
        self.assertFalse(self.pending.exists())
        self.assert_success(self.commit())
        self.assertEqual(self.cache.read_bytes(), previous)

    def test_failed_atomic_cache_replacement_preserves_previous_good_configuration(self):
        previous = self.seed_cache(config="homepage=https://previous.example\n")
        self.assert_success(self.select())
        self.assertTrue(self.pending.exists())
        # Inject failure at the filesystem publication boundary, after the new
        # record has been written. This must not truncate or remove the old one.
        spec = importlib.util.spec_from_file_location("kiosk_config_cache_test", SCRIPT)
        helper = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(helper)
        messages = io.StringIO()
        with mock.patch.object(helper.os, "replace", side_effect=OSError(errno.ENOSPC, "full")):
            with contextlib.redirect_stdout(messages):
                helper.commit(self.cache_dir, self.pending)
        self.assertIn("Warning", messages.getvalue())
        self.assertNotIn(self.remote_url, messages.getvalue())
        self.assertNotIn("kiosk-private-password", messages.getvalue())
        self.assertEqual(self.cache.read_bytes(), previous)
        self.assertEqual(set(self.cache_dir.iterdir()), {self.cache})
        self.assertFalse(self.pending.exists())
        self.fresh_boot()
        self.assert_success(self.select(status=7))
        self.assert_effective_homepage("https://previous.example")

    def test_cache_with_nonprivate_permissions_is_not_used(self):
        previous = self.seed_cache()
        for path, mode in ((self.cache, 0o644), (self.cache_dir, 0o755)):
            with self.subTest(path=path.name):
                self.cache.chmod(0o600)
                self.cache_dir.chmod(0o700)
                path.chmod(mode)
                self.fresh_boot()
                local = self.config.read_bytes()
                self.assert_success(self.select(status=7))
                self.assertEqual(self.config.read_bytes(), local)
                self.assertEqual(self.cache.read_bytes(), previous)

    def test_missing_or_invalid_pending_never_damages_good_cache(self):
        previous = self.seed_cache()
        self.assert_success(self.commit())
        self.assertEqual(self.cache.read_bytes(), previous)
        self.pending.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.pending.write_text("{incomplete candidate")
        self.assert_success(self.commit())
        self.assertEqual(self.cache.read_bytes(), previous)

    def test_unwritable_cache_destination_does_not_discard_successful_remote(self):
        self.cache_dir.parent.mkdir()
        self.cache_dir.write_text("a regular file, not a directory")
        self.assert_success(self.select())
        self.assert_effective_homepage("https://remote.example/?order=1&mode=kiosk")
        self.assert_success(self.commit())
        self.assertEqual(self.cache_dir.read_text(), "a regular file, not a directory")

    def test_unavailable_pending_directory_does_not_discard_successful_remote(self):
        previous = self.seed_cache()
        self.pending.parent.write_text("not a directory")
        self.assert_success(self.select())
        self.assert_effective_homepage("https://remote.example/?order=1&mode=kiosk")
        self.assertEqual(self.cache.read_bytes(), previous)

    def test_remote_request_keeps_bounded_curl_timeouts(self):
        self.assert_success(self.select(status=28))
        arguments = json.loads(self.curl_report.read_text())
        self.assertEqual(arguments[arguments.index("--connect-timeout") + 1], "10")
        self.assertEqual(arguments[arguments.index("--max-time") + 1], "30")
        self.assertIn(self.remote_url, arguments)


class RealHttpConfigCache(ConfigCacheFixture, unittest.TestCase):
    """Real HTTP checks are additional to, not replacements for, transport fixtures."""

    def setUp(self):
        super().setUp()
        self.real_curl = shutil.which("curl")
        if not self.real_curl:
            self.skipTest("curl is required for the local HTTP integration test")
        self.http_status = 200
        self.http_body = self.remote_text.encode()
        self.truncate_response = False
        fixture = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path.startswith("/redirect"):
                    self.send_response(302)
                    self.send_header("Location", "/kiosk.conf")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(fixture.http_status)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                length = len(fixture.http_body) + (100 if fixture.truncate_response else 0)
                self.send_header("Content-Length", str(length))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(fixture.http_body)
                self.wfile.flush()
                self.close_connection = True

            def log_message(self, _format, *args):
                pass

        try:
            self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        except OSError as error:
            if error.errno in (errno.EACCES, errno.EPERM, errno.EAFNOSUPPORT):
                self.skipTest(f"loopback listener unavailable in this sandbox: {error.errno}")
            raise
        self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.server_thread.start()
        self.addCleanup(self.stop_server)
        self.remote_url = (
            f"http://127.0.0.1:{self.server.server_port}/kiosk.conf?token=kiosk-private-token"
        )
        self.write_local()

    def stop_server(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server_thread.join(timeout=3)
            self.server = None

    def test_real_http_success_failure_and_connection_refusal_across_fresh_boots(self):
        self.assert_success(self.select(curl=self.real_curl))
        self.assert_success(self.commit())
        previous = self.cache.read_bytes()
        self.http_status = 503
        self.http_body = b"<html>Configuration service unavailable</html>"
        self.fresh_boot()
        self.assert_success(self.select(curl=self.real_curl))
        self.assert_effective_homepage("https://remote.example/?order=1&mode=kiosk")
        self.assertEqual(self.cache.read_bytes(), previous)
        self.stop_server()
        self.fresh_boot()
        self.assert_success(self.select(curl=self.real_curl))
        self.assert_effective_homepage("https://remote.example/?order=1&mode=kiosk")
        self.assertEqual(self.cache.read_bytes(), previous)

    def test_real_http_invalid_200_and_truncated_body_do_not_replace_cache(self):
        previous = self.seed_cache()
        for label, body, truncate in (
            ("empty", b"", False),
            ("HTML", b"<html>Login required</html>", False),
            ("malformed", b"homepage=https://invalid.example\ninvalid line\n", False),
            ("truncated", b"homepage=https://uncommitted.example\n", True),
        ):
            with self.subTest(response=label):
                self.http_body = body
                self.truncate_response = truncate
                self.fresh_boot()
                self.assert_success(self.select(curl=self.real_curl))
                self.assert_effective_homepage("https://remote.example/?order=1&mode=kiosk")
                self.assertEqual(self.cache.read_bytes(), previous)
                self.assertFalse(self.pending.exists())

    def test_real_http_redirect_and_later_update_keep_original_source_identity(self):
        self.remote_url = self.remote_url.replace("/kiosk.conf?", "/redirect?")
        self.write_local()
        self.assert_success(self.select(curl=self.real_curl))
        self.assert_success(self.commit())
        self.assertEqual(json.loads(self.cache.read_text())["url"], self.remote_url)
        self.http_body = b"homepage=https://updated.example\nbrowser_mode=fullscreen\n"
        self.fresh_boot()
        self.assert_success(self.select(curl=self.real_curl))
        self.assert_success(self.commit())
        self.http_status = 404
        self.fresh_boot()
        self.assert_success(self.select(curl=self.real_curl))
        self.assert_effective_homepage("https://updated.example")


if __name__ == "__main__":
    unittest.main()
