"""Configuration boundary tests: parsing, fallback, secrets and boot ordering."""

import base64
import contextlib
import copy
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import kiosk_config as config

spec = importlib.util.spec_from_file_location("kiosk_config_loader", ROOT / "scripts/kiosk-config-loader.py")
loader = importlib.util.module_from_spec(spec)
spec.loader.exec_module(loader)
LAYOUTS = {"ru", "us", "de"}
ALGORITHM = b"ssh-ed25519"
PUBLIC_KEY = "ssh-ed25519 " + base64.b64encode(
    struct.pack(">I", len(ALGORITHM)) + ALGORITHM + struct.pack(">I", 32) + b"a" * 32
).decode() + " test-key"


def validated(text, **kwargs):
    raw, warnings = config.parse(text, remote=kwargs.pop("remote", False))
    values, additional = config.validate(raw, layouts=LAYOUTS, **kwargs)
    return values, warnings + additional


class Schema(unittest.TestCase):
    def test_crlf_bom_comments_and_literal_values(self):
        values, warnings = validated(
            "\ufeff # header\r\nhomepage=https://astrafoto.ru/?a=b&next=c#photos\r\n"
            "connection=wifi\r\nwifi_ssid=Photo shop\r\n"
            "wifi_password=\"  a'#$()=secret  \"\r\nlocale=ru_RU.UTF-8\r\n")
        self.assertEqual(values["wifi_password"], "  a'#$()=secret  ")
        self.assertEqual(values["locale"], "ru_RU.UTF-8")
        self.assertEqual(values["homepage"], "https://astrafoto.ru/?a=b&next=c#photos")
        self.assertEqual(warnings, [])
        round_trip, _ = validated(config.as_text(values, private=True))
        self.assertEqual(round_trip, values)

    def test_unknown_legacy_and_auto_install_alias(self):
        values, warnings = validated("home_page=secret-value\nshutdown_menu=yes\nauto-install=no\n")
        self.assertFalse(values["auto_install"])
        self.assertEqual(len(warnings), 3)
        self.assertNotIn("secret-value", " ".join(warnings))

    def test_reject_duplicate_malformed_and_control_lines(self):
        for text in ("homepage=https://one.test\nhomepage=https://two.test\n",
                     "<html>failed</html>", "wifi_ssid=a\x00b", "hostname=\"unclosed"):
            with self.subTest(text=text), self.assertRaises(config.ConfigError):
                validated(text)

    def test_invalid_locale_keeps_english(self):
        for value in ("", "fr_FR.UTF-8", "'unclosed", "$(touch /tmp/not-executed)"):
            with self.subTest(value=value):
                values, warnings = validated("locale=" + value)
                self.assertEqual(values["locale"], "en_US.UTF-8")
                self.assertTrue(warnings)

    def test_boolean_integer_and_enum_boundaries(self):
        for text in ("sound=maybe", "session_idle=-1", "session_idle=10081",
                     "session_warning=0", "hide_mouse=abc", "admin_ssh_port=65536",
                     "browser_mode=desktop", "keyboard_switch=run-program"):
            with self.subTest(text=text), self.assertRaises(config.ConfigError):
                validated(text)
        values, _ = validated("sound=no\nsession_idle=10\nsession_warning=45\nhide_mouse=5")
        self.assertIs(values["sound"], False)
        self.assertEqual(values["session_idle"], 10)

    def test_keyboard_schedules_timezone_and_hostname(self):
        values, _ = validated("primary_keyboard_layout=us\nsecondary_keyboard_layout=ru\n"
            "keyboard_switch=alt_shift\ndisplay_on=21:00\ndisplay_off=09:00\n"
            "timezone=Asia/Vladivostok\nreboot_at=04:30\nhostname=Photo-Kiosk-01")
        self.assertEqual(values["hostname"], "photo-kiosk-01")
        self.assertEqual(values["display_on"], "21:00")
        for text in ("primary_keyboard_layout=missing", "secondary_keyboard_layout=ru",
                     "display_on=09:00", "display_on=09:00\ndisplay_off=09:00",
                     "reboot_at=24:00", "timezone=../../etc/passwd", "timezone=Missing/Zone",
                     "hostname=-bad", "hostname=bad/name"):
            with self.subTest(text=text), self.assertRaises(config.ConfigError):
                validated(text)

    def test_static_ipv4_and_wifi_validation(self):
        values, _ = validated("dhcp=no\nip=192.168.0.50\nnetmask=255.255.255.0\n"
                              "gateway=192.168.0.1\ndns=192.168.0.1|1.1.1.1")
        self.assertEqual(values["dns"], ["192.168.0.1", "1.1.1.1"])
        for text in ("dhcp=no", "netmask=255.255.0.255", "ip=300.0.0.1",
                     "dhcp=no\nip=192.168.0.2\ngateway=10.0.0.1", "dns=not-an-ip",
                     "connection=wifi", "connection=wifi\nwifi_ssid=test\nwifi_password=short",
                     "network_interface=eth0;reboot"):
            with self.subTest(text=text), self.assertRaises(config.ConfigError):
                validated(text)
        values, _ = validated("connection=wifi\nwifi_ssid=test\nwifi_security=open")
        self.assertEqual(values["wifi_password"], "")

    def test_permission_origins_and_navigation_filters_are_distinct(self):
        values, _ = validated("whitelist=astrafoto.ru|https://example.test/order*\n"
            "popup_whitelist=https://astrafoto.ru\ncamera_whitelist=https://[*.]example.test/")
        self.assertEqual(values["popup_whitelist"], ["https://astrafoto.ru"])
        for value in ("*", "https://example.test/path", "https://u:p@example.test", "file:///etc/passwd",
                      "https://example.test?token=x", "http://example.test:99999", "https://[*.]/",
                      "https://bad<host>", "https://foo..example"):
            with self.subTest(value=value), self.assertRaises(config.ConfigError):
                validated("camera_whitelist=" + value)

    def test_private_values_are_never_in_public_settings(self):
        values, _ = validated("wifi_password=secret-password\nkiosk_config=https://config.test/kiosk?token=secret\n"
                              "admin_ssh=yes\nadmin_ssh_key=" + PUBLIC_KEY)
        public = json.dumps(config.public_values(values)) + config.as_text(values)
        report = json.dumps(config.redacted_values(values))
        for secret in ("secret-password", "token=secret", PUBLIC_KEY):
            self.assertNotIn(secret, public)
            self.assertNotIn(secret, report)
        self.assertIn("[redacted]", report)
        truncated = "ssh-ed25519 " + base64.b64encode(
            struct.pack(">I", len(ALGORITHM)) + ALGORITHM + b"x").decode()
        for value in ("", "not-a-key", "ssh-ed25519 BADBASE64", "ssh-rsa " + PUBLIC_KEY.split()[1], truncated):
            with self.subTest(value=value), self.assertRaises(config.ConfigError):
                validated("admin_ssh=yes\nadmin_ssh_key=" + value)


class Fallback(unittest.TestCase):
    def setUp(self):
        self.local, _ = validated("homepage=https://local.test\nwhitelist=local.test\n"
            "connection=wifi\nwifi_ssid=PhotoWiFi\nwifi_password=private-secret\n"
            "kiosk_config=https://config.test/kiosk.conf\nadmin_ssh=yes\nadmin_ssh_key=" + PUBLIC_KEY)
        self.sources = {key: "KIOSK_CFG" for key in config.DEFAULTS}

    def test_partial_local_and_uncached_error_use_the_factory_homepage(self):
        factory, _ = validated((ROOT / "configs/default.conf").read_text())
        self.assertEqual(config.DEFAULTS["homepage"], factory["homepage"])
        for text, expected_valid in (("locale=ru_RU.UTF-8", True), ("invalid line", False)):
            with self.subTest(text=text):
                values, _, _, good = loader.local_selection(
                    text, factory, None, LAYOUTS, "KIOSK_CFG")
                self.assertEqual(good, expected_valid)
                self.assertEqual(values["homepage"], factory["homepage"])

    def test_remote_replaces_browser_but_cannot_change_local_authority(self):
        values, sources, warnings, good = loader.remote_selection(
            "homepage=https://remote.test\nlocale=ru_RU.UTF-8\nconnection=wired\n"
            "wifi_password=\"malformed\nadmin_ssh=no\nauto_install=yes\n",
            self.local, self.sources, None, LAYOUTS)
        self.assertTrue(good)
        self.assertEqual(values["homepage"], "https://remote.test")
        self.assertEqual(values["whitelist"], [])
        self.assertEqual(values["connection"], "wifi")
        self.assertEqual(values["wifi_password"], "private-secret")
        self.assertTrue(values["admin_ssh"])
        self.assertFalse(values["auto_install"])
        self.assertEqual(sources["homepage"], "remote")
        self.assertEqual(sources["connection"], "KIOSK_CFG")
        self.assertNotIn("malformed", " ".join(warnings))

    def test_remote_error_uses_matching_valid_cache_or_local(self):
        previous = copy.deepcopy(self.local)
        previous["homepage"] = "https://last-valid.test"
        for text in (None, "<html>error</html>", "", "homepage=javascript:bad"):
            with self.subTest(text=text):
                values, _, _, good = loader.remote_selection(text, self.local, self.sources, previous, LAYOUTS)
                self.assertFalse(good)
                self.assertEqual(values["homepage"], "https://last-valid.test")
        self.local["config_fallback"] = "local"
        values, _, _, _ = loader.remote_selection(None, self.local, self.sources, previous, LAYOUTS)
        self.assertEqual(values["homepage"], "https://local.test")

    def test_invalid_local_cache_does_not_authorize_ssh_or_installation(self):
        previous = copy.deepcopy(self.local)
        previous["auto_install"] = True
        values, sources, warnings, good = loader.local_selection(
            "admin_ssh=invalid", config.DEFAULTS, previous, LAYOUTS, "KIOSK_CFG")
        self.assertFalse(good)
        self.assertFalse(values["admin_ssh"])
        self.assertFalse(values["auto_install"])
        self.assertEqual(values["admin_ssh_key"], "")
        self.assertEqual(values["wifi_password"], "private-secret")
        self.assertEqual(sources["admin_ssh"], "disabled-after-local-error")
        self.assertTrue(warnings)

    def test_cache_identity_types_and_atomic_file_permissions(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cache.json"
            loader.cache_write(path, self.local, url_digest="matching")
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(loader.cache_read(path, LAYOUTS, url_digest="matching"), self.local)
            self.assertIsNone(loader.cache_read(path, LAYOUTS, url_digest="different"))
            before = path.read_bytes()
            with mock.patch.object(loader.os, "replace", side_effect=OSError("failed")):
                with self.assertRaises(OSError):
                    loader.atomic_write(path, "replacement")
            self.assertEqual(path.read_bytes(), before)
            broken = copy.deepcopy(self.local)
            broken["admin_ssh"] = "yes"
            loader.cache_write(path, broken)
            self.assertIsNone(loader.cache_read(path, LAYOUTS))
            for value in (None, [], "invalid"):
                path.write_text(json.dumps(value))
                self.assertIsNone(loader.cache_read(path, LAYOUTS))


class ConfigIO(unittest.TestCase):
    def test_missing_device_and_missing_file_differ_from_a_failed_mount(self):
        device = mock.Mock(spec=Path)
        device.stat.return_value = mock.Mock(st_mode=stat.S_IFBLK)
        with tempfile.TemporaryDirectory() as directory:
            mountpoint = Path(directory) / "mount"
            with mock.patch.object(loader.subprocess, "run") as run:
                run.return_value = subprocess.CompletedProcess([], 1)
                with self.assertRaises(OSError):
                    loader.mount_local_config(device, mountpoint)

                run.return_value = subprocess.CompletedProcess([], 0)
                self.assertEqual(loader.mount_local_config(device, mountpoint), (None, True))
                local = mountpoint / "kiosk.conf"
                local.write_text("homepage=https://local.test\n")
                self.assertEqual(loader.mount_local_config(device, mountpoint), (local, True))

                run.reset_mock()
                device.stat.side_effect = FileNotFoundError()
                self.assertEqual(loader.mount_local_config(device, mountpoint), (None, False))
                run.assert_not_called()

    def test_remote_url_stays_in_escaped_stdin_on_success_and_failure(self):
        url = r'https://config.test/kiosk.conf?token=a"b\secret&name=фото#part'
        self.assertEqual(config.http_url(url, "kiosk_config"), url)
        expected_input = 'url = "https://config.test/kiosk.conf?token=a\\"b\\\\secret&name=фото#part"\n'.encode()
        for outcome in ("success", "http-error", "timeout"):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as directory:
                destination = Path(directory)

                def curl(command, **kwargs):
                    self.assertNotIn(url, command)
                    self.assertNotIn("token=", " ".join(command))
                    self.assertEqual(command[command.index("--config") + 1], "-")
                    self.assertEqual(kwargs["input"], expected_input)
                    self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
                    self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
                    self.assertEqual(kwargs["timeout"], 35)
                    for option, value in (("--proto", "=http,https"),
                                          ("--proto-redir", "=http,https"),
                                          ("--connect-timeout", "10"), ("--max-time", "30"),
                                          ("--max-filesize", str(config.MAX_CONFIG_BYTES))):
                        self.assertEqual(command[command.index(option) + 1], value)
                    self.assertNotIn("--insecure", command)
                    self.assertNotIn("-k", command)
                    output_file = Path(command[command.index("--output") + 1])
                    self.assertEqual(stat.S_IMODE(output_file.stat().st_mode), 0o600)
                    if outcome == "timeout":
                        raise subprocess.TimeoutExpired(command, 35)
                    if outcome == "success":
                        output_file.write_text("homepage=https://remote.test\n")
                    return subprocess.CompletedProcess(command, 0 if outcome == "success" else 22)

                stdout, stderr = io.StringIO(), io.StringIO()
                with mock.patch.object(loader.subprocess, "run", side_effect=curl), \
                        contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                    fetched = loader.download(url, "curl", destination)
                self.assertEqual(fetched, "homepage=https://remote.test\n" if outcome == "success" else None)
                self.assertEqual(stdout.getvalue() + stderr.getvalue(), "")
                self.assertEqual(list(destination.iterdir()), [])


class BootIntegration(unittest.TestCase):
    def test_failed_config_mount_uses_cache_without_replacing_saved_network_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime, state = root / "runtime", root / "state"
            default = root / "default.conf"
            default.write_text("homepage=https://factory.test\n")
            cached, _ = validated("homepage=https://last-local.test\nconnection=wifi\n"
                                  "wifi_ssid=Photos\nwifi_password=private-secret\n"
                                  "admin_ssh=yes\nauto_install=yes\nadmin_ssh_key=" + PUBLIC_KEY)
            cache_path = state / "local-last-valid.json"
            loader.cache_write(cache_path, cached)
            before = cache_path.read_bytes()
            applied = []

            def helper(command, timeout):
                if command[1] == "network":
                    path = Path(command[command.index("--config") + 1])
                    applied.append(json.loads(path.read_text()))
                return True

            args = ["--boot", "--defaults", str(default), "--runtime", str(runtime),
                    "--state", str(state), "--effective-text", str(root / "effective.conf"),
                    "--xkb-rules", str(root / "missing.xml")]
            with mock.patch.object(loader.os, "geteuid", return_value=0), \
                    mock.patch.object(loader, "mount_local_config", side_effect=OSError("failed mount")), \
                    mock.patch.object(loader, "run_helper", side_effect=helper), \
                    contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(loader.main(args), 0)
            self.assertEqual(len(applied), 1)
            self.assertEqual(applied[0]["connection"], "wifi")
            self.assertEqual(applied[0]["wifi_password"], "private-secret")
            self.assertEqual(applied[0]["homepage"], "https://last-local.test")
            self.assertFalse(applied[0]["admin_ssh"])
            self.assertFalse(applied[0]["auto_install"])
            self.assertEqual(cache_path.read_bytes(), before)
            report = json.loads((runtime / "config-report.json").read_text())
            self.assertEqual(report["sources"]["homepage"], "last-valid-local")
            self.assertTrue(any("local configuration rejected" in item for item in report["warnings"]))

    def test_network_precedes_remote_and_only_private_files_contain_secrets(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime, state = root / "runtime", root / "state"
            local = root / "local.conf"
            default = root / "default.conf"
            default.write_text("homepage=https://default.test\n")
            local.write_text("homepage=https://local.test\nconnection=wifi\nwifi_ssid=Photos\n"
                             "wifi_password=secret-pass\nkiosk_config=https://config.test/kiosk.conf\n")
            events = []

            def helper(command, timeout):
                path = Path(command[command.index("--config") + 1])
                values = json.loads(path.read_text())
                events.append(command[1])
                if command[1] == "network":
                    self.assertEqual(values["wifi_password"], "secret-pass")
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                if command[1] == "--config":
                    self.assertNotIn("wifi_password", values)
                return True

            def remote(url, curl, destination):
                self.assertEqual(events, ["network"])
                events.append("download")
                return "homepage=https://remote.test\nlocale=ru_RU.UTF-8\nadmin_ssh=yes\n"

            args = ["--boot", "--local", str(local), "--defaults", str(default),
                    "--runtime", str(runtime), "--state", str(state),
                    "--effective-text", str(root / "effective.conf"),
                    "--xkb-rules", str(root / "missing.xml")]
            output, error = io.StringIO(), io.StringIO()
            with mock.patch.object(loader.os, "geteuid", return_value=0), \
                    mock.patch.object(loader, "run_helper", side_effect=helper), \
                    mock.patch.object(loader, "download", side_effect=remote), \
                    contextlib.redirect_stdout(output), contextlib.redirect_stderr(error):
                self.assertEqual(loader.main(args), 0)
            self.assertEqual(events, ["network", "download", "system", "--config"])
            public = (runtime / "effective.json").read_text() + (runtime / "config-report.json").read_text()
            public += (root / "effective.conf").read_text() + output.getvalue() + error.getvalue()
            self.assertNotIn("secret-pass", public)
            self.assertNotIn("https://config.test/kiosk.conf", public)
            values = json.loads((runtime / "effective.json").read_text())
            self.assertEqual(values["homepage"], "https://remote.test")
            self.assertFalse(values["admin_ssh"])
            installed, _ = validated((runtime / "install.conf").read_text())
            self.assertEqual(installed["wifi_password"], "secret-pass")
            self.assertFalse(installed["auto_install"])
            self.assertEqual(stat.S_IMODE((runtime / "install.conf").stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE((runtime / "effective.json").stat().st_mode), 0o644)


if __name__ == "__main__":
    unittest.main()
