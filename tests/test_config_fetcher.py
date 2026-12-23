"""Exercise remote-config fallback using the real shell body and a fake curl.

All configuration and device paths are redirected into a temporary directory;
no network request or real mount is performed.
"""

import json
import os
from pathlib import Path
import stat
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
        self.ownership_report = self.base / "ownership.json"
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
        # Native checks run without root. Check the requested ownership here;
        # the FAT/PAM VM check exercises the real root:kiosk permissions.
        self.chown = self.make_executable("chown", r'''
import json
import os
from pathlib import Path
import sys
Path(os.environ["TEST_OWNERSHIP_REPORT"]).write_text(json.dumps(sys.argv[1:]))
''')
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
            "${pkgs.coreutils}/bin/chown": str(self.chown),
            "${pkgs.coreutils}/bin/chmod": "chmod",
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

    def run_fetcher(self, curl_exit, *, create_existing=True, mask=0o022):
        self.ownership_report.unlink(missing_ok=True)
        if create_existing:
            self.config.write_text(self.local_text)
        return subprocess.run(
            ["bash", str(self.launcher)],
            env=os.environ | {
                "TEST_CURL_REPORT": str(self.curl_report),
                "TEST_CURL_EXIT": str(curl_exit),
                "TEST_MEDIA_REPORT": str(self.media_report),
                "TEST_OWNERSHIP_REPORT": str(self.ownership_report),
            },
            capture_output=True, text=True, timeout=5, umask=mask,
        )

    def assert_published_permissions(self):
        self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o640)
        self.assertEqual(json.loads(self.ownership_report.read_text()),
                         ["root:kiosk", "--", str(self.config)])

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
                self.assert_published_permissions()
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
        self.assert_published_permissions()
        self.assertIn("[kiosk-config] Remote config loaded", completed.stdout)
        self.assertIn("[kiosk-config] Configuration complete", completed.stdout)
        self.assertNotIn(self.remote_url, completed.stdout + completed.stderr)

    def test_diagnostic_snapshot_is_used_without_mounting_the_same_volume(self):
        diagnostics = self.base / "boot-diagnostics"
        diagnostics.mkdir(mode=0o700)
        (diagnostics / "enabled").write_text("yes\n")
        local = "homepage=https://diagnostic-local.example\nauto_install=no\n"
        (diagnostics / "local-config").write_text(local)
        (diagnostics / "local-config").chmod(0o600)
        # This would enter the ordinary mount branch if the snapshot was ignored.
        (self.base / "absent-usb-device").touch()
        # Boot has no pre-existing effective config. Precreating it as 0644
        # hides cp inheriting 0600 from the private diagnostic snapshot.
        completed = self.run_fetcher(28, create_existing=False, mask=0o077)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(self.config.read_text(), local)
        self.assert_published_permissions()
        self.assertEqual(stat.S_IMODE((diagnostics / "local-config").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(diagnostics.stat().st_mode), 0o700)
        self.assertIn("Using local configuration snapshot", completed.stdout)
        self.assertFalse(self.media_report.exists(), "must not mount or unmount diagnostic media")
        self.assertFalse(self.curl_report.exists())

    def test_snapshot_remote_success_and_fallback_publish_readable_config(self):
        diagnostics = self.base / "boot-diagnostics"
        diagnostics.mkdir(mode=0o700)
        (diagnostics / "enabled").write_text("yes\n")
        snapshot = diagnostics / "local-config"
        snapshot.write_text(self.local_text)
        snapshot.chmod(0o600)
        for curl_exit in (0, 22, 28):
            with self.subTest(curl_exit=curl_exit):
                self.config.unlink(missing_ok=True)
                completed = self.run_fetcher(curl_exit, create_existing=False, mask=0o077)
                self.assertEqual(completed.returncode, 0, completed.stderr)
                expected = ("homepage=https://remote.example\nbrowser_mode=fullscreen\n"
                            "auto_install=no\n") if curl_exit == 0 else self.local_text
                self.assertEqual(self.config.read_text(), expected)
                self.assert_published_permissions()
                self.assertEqual(snapshot.read_text(), self.local_text)
                self.assertEqual(stat.S_IMODE(snapshot.stat().st_mode), 0o600)
                self.assertFalse(Path(str(self.config) + ".remote").exists())

    def test_default_config_is_published_without_inheriting_store_mode(self):
        source = self.config_dir / "default.conf"
        # This unprivileged harness can chmod its copy but cannot append to a
        # 0444 file as the real root service can. Content rewrites are covered
        # by the local/remote cases and the real service in the VM check.
        local = "homepage=https://default.example\nbrowser_mode=fullscreen\n"
        source.write_text(local)
        source.chmod(0o444)
        completed = self.run_fetcher(28, create_existing=False, mask=0o077)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(self.config.read_text(), local)
        self.assert_published_permissions()
        self.assertEqual(stat.S_IMODE(source.stat().st_mode), 0o444)

    def test_usb_config_is_published_without_inheriting_mount_mode(self):
        (self.base / "absent-usb-device").touch()
        mountpoint = self.base / "usb-mount"
        mountpoint.mkdir()
        source = mountpoint / "kiosk.conf"
        local = "homepage=https://usb.example\nauto_install=no\n"
        source.write_text(local)
        source.chmod(0o755)
        completed = self.run_fetcher(28, create_existing=False, mask=0o077)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(self.config.read_text(), local)
        self.assert_published_permissions()
        self.assertEqual(stat.S_IMODE(source.stat().st_mode), 0o755)
        self.assertEqual(len(self.media_report.read_text().splitlines()), 2)

    def test_existing_private_config_gets_runtime_read_permissions(self):
        local = "homepage=https://existing.example\n"
        self.config.write_text(local)
        self.config.chmod(0o600)
        completed = self.run_fetcher(28, create_existing=False, mask=0o077)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(self.config.read_text(), local)
        self.assert_published_permissions()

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
