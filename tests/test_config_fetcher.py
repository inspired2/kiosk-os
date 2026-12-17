"""Exercise remote-config fallback using the real shell body and a fake curl.

All configuration and device paths are redirected into a temporary directory;
no network request or real mount is performed.
"""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[1]


class ConfigFetcher(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="kiosk-config-fetcher-test-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.config_dir = self.base / "kiosk"
        self.config_dir.mkdir()
        self.config = self.config_dir / "config"
        self.curl_report = self.base / "curl.json"
        self.media_report = self.base / "media-calls.txt"
        self.remote_url = "https://config.example/kiosk.conf?token=not-for-logs"
        self.local_text = (
            "connection=wired\n"
            "homepage=https://local.example\n"
            f"kiosk_config={self.remote_url}\n"
            "auto_install=no\n"
        )
        self.curl = self.make_executable("curl", r'''
import json
import os
from pathlib import Path
import sys
Path(os.environ["TEST_CURL_REPORT"]).write_text(json.dumps(sys.argv[1:]))
Path(sys.argv[sys.argv.index("-o") + 1]).write_text(
    "homepage=https://remote.example\nbrowser_mode=fullscreen\nauto_install=yes\n")
raise SystemExit(int(os.environ["TEST_CURL_EXIT"]))
''')
        self.noop = self.make_executable("noop", "raise SystemExit(0)\n")
        self.media = self.make_executable("media", r'''
import os
from pathlib import Path
import sys
with Path(os.environ["TEST_MEDIA_REPORT"]).open("a") as report:
    report.write(" ".join(sys.argv[1:]) + "\n")
''')

        source = (ROOT / "modules/config-fetcher.nix").read_text()
        start = 'configFetcherScript = pkgs.writeShellScript "kiosk-config-fetcher" \'\''
        body = source.split(start, 1)[1].split("\n  '';", 1)[0]
        body = textwrap.dedent(body).replace("''${", "${")
        replacements = {
            "/etc/kiosk": str(self.config_dir),
            "/dev/disk/by-label/KIOSK_CFG": str(self.base / "absent-usb-device"),
            "/mnt/kiosk-cfg": str(self.base / "usb-mount"),
            "/run/kiosk-boot-diagnostics": str(self.base / "boot-diagnostics"),
            "/etc/wpa_supplicant.conf": str(self.base / "wpa_supplicant.conf"),
            "/etc/localtime": str(self.base / "localtime"),
            "/etc/udev/rules.d": str(self.base / "udev-rules"),
            "/etc/chromium/policies/managed": str(self.base / "policies"),
            "${pkgs.curl}/bin/curl": str(self.curl),
            "${pkgs.wpa_supplicant}/bin/wpa_passphrase": str(self.noop),
            "mount -o ro ": f"{self.media} -o ro ",
            "umount ": f"{self.media} ",
            "udevadm ": f"{self.noop} ",
        }
        for original, substitute in replacements.items():
            body = body.replace(original, substitute)
        # A regular fixture represents the device in this shell-only harness.
        body = body.replace(f"[ -b {self.base / 'absent-usb-device'} ]",
                            f"[ -e {self.base / 'absent-usb-device'} ]")
        self.launcher = self.base / "fetch-config.sh"
        self.launcher.write_text(body)

    def make_executable(self, name, body):
        path = self.base / name
        path.write_text(f"#!{sys.executable}\n" + textwrap.dedent(body))
        path.chmod(0o700)
        return path

    def run_fetcher(self, curl_exit):
        self.config.write_text(self.local_text)
        return subprocess.run(
            ["bash", str(self.launcher)],
            env=os.environ | {
                "TEST_CURL_REPORT": str(self.curl_report),
                "TEST_CURL_EXIT": str(curl_exit),
                "TEST_MEDIA_REPORT": str(self.media_report),
            },
            capture_output=True, text=True, timeout=5,
        )

    def assert_bounded_request(self):
        arguments = json.loads(self.curl_report.read_text())
        self.assertEqual(arguments[arguments.index("--connect-timeout") + 1], "10")
        self.assertEqual(arguments[arguments.index("--max-time") + 1], "30")
        self.assertIn("-sfL", arguments)
        self.assertIn(self.remote_url, arguments)

    def test_failed_or_timed_out_download_keeps_local_config_and_finishes(self):
        for curl_exit in (22, 28):
            with self.subTest(curl_exit=curl_exit):
                completed = self.run_fetcher(curl_exit)
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assert_bounded_request()
                self.assertEqual(self.config.read_text(), self.local_text)
                self.assertFalse(Path(str(self.config) + ".remote").exists())
                self.assertIn("Remote config fetch failed, using local", completed.stdout)
                self.assertIn("[kiosk-config] Configuration complete", completed.stdout)
                self.assertNotIn(self.remote_url, completed.stdout + completed.stderr)

    def test_successful_download_still_preserves_local_install_setting(self):
        completed = self.run_fetcher(0)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assert_bounded_request()
        self.assertEqual(self.config.read_text(),
                         "homepage=https://remote.example\n"
                         "browser_mode=fullscreen\nauto_install=no\n")
        self.assertFalse(Path(str(self.config) + ".remote").exists())
        self.assertIn("[kiosk-config] Remote config loaded", completed.stdout)
        self.assertIn("[kiosk-config] Configuration complete", completed.stdout)
        self.assertNotIn(self.remote_url, completed.stdout + completed.stderr)

    def test_diagnostic_snapshot_is_used_without_mounting_the_same_volume(self):
        diagnostics = self.base / "boot-diagnostics"
        diagnostics.mkdir()
        (diagnostics / "enabled").write_text("yes\n")
        local = "homepage=https://diagnostic-local.example\nauto_install=no\n"
        (diagnostics / "local-config").write_text(local)
        # This would enter the ordinary mount branch if the snapshot was ignored.
        (self.base / "absent-usb-device").touch()
        completed = self.run_fetcher(28)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(self.config.read_text(), local)
        self.assertIn("Using local configuration snapshot", completed.stdout)
        self.assertFalse(self.media_report.exists(), "must not mount or unmount diagnostic media")
        self.assertFalse(self.curl_report.exists())

    def test_unpublished_diagnostic_snapshot_is_ignored(self):
        diagnostics = self.base / "boot-diagnostics"
        diagnostics.mkdir()
        (diagnostics / "local-config").write_text("homepage=https://incomplete.example\n")
        completed = self.run_fetcher(28)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(self.config.read_text(), self.local_text)
        self.assertNotIn("Using local configuration snapshot", completed.stdout)


if __name__ == "__main__":
    unittest.main()
