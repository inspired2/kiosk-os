"""System-setting transactions, using temporary files and command substitutes."""

import base64
import configparser
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest
from unittest import mock


SOURCE = Path(__file__).resolve().parents[1] / "scripts/kiosk-system-settings.py"
SPEC = importlib.util.spec_from_file_location("kiosk_system_settings", SOURCE)
settings = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(settings)
KEY_BLOB = (struct.pack(">I", 11) + b"ssh-ed25519" + struct.pack(">I", 32) + bytes(range(32)))
PUBLIC_KEY = "ssh-ed25519 " + base64.b64encode(KEY_BLOB).decode() + " test-key"


class Commands:
    def __init__(self):
        self.calls = []
        self.devices = "enp1s0:ethernet:disconnected\nwlan0:wifi:disconnected\nlo:loopback:connected\n"
        self.active = ""
        self.fail_activation = False
        self.fail_key = False
        self.fail_start = False
        self.ssh_active = False

    def __call__(self, *args, check=True, timeout=40):
        self.calls.append(args)
        output = ""
        code = 0
        if args[:2] == ("nmcli", "-t"):
            output = self.devices if "DEVICE,TYPE,STATE" in args else self.active
        elif args[:4] == ("nmcli", "--wait", "30", "connection") and self.fail_activation:
            code = 10
        elif args[0] == "ssh-keygen" and self.fail_key:
            code = 255
        elif args[:2] == ("systemctl", "restart") and self.fail_start:
            code = 1
        elif args[:2] == ("systemctl", "is-active"):
            code = 0 if self.ssh_active else 3
        elif args[0] in ("iptables", "ip6tables") and "-C" in args:
            code = 1
        if check and code:
            raise settings.SettingsError("simulated command failure")
        return subprocess.CompletedProcess(args, code, output, "")


class SystemSettings(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.paths = settings.Paths(self.root)
        self.commands = Commands()
        self.applier = settings.Applier(self.paths, self.commands, required_uid=os.getuid())
        self.paths.zoneinfo.mkdir(parents=True)
        for zone in ("Europe/Berlin", "Asia/Vladivostok", "Etc/UTC"):
            target = self.paths.zoneinfo / zone
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"TZif" + b"test fixture")

    def profile(self, config, interface="enp1s0"):
        parser = configparser.ConfigParser(interpolation=None)
        parser.read_string(settings.network_profile(config, interface))
        return parser

    def test_static_ipv4_and_dns_are_applied_to_the_selected_interface(self):
        config = {"connection": "wired", "dhcp": False, "ip": "192.168.0.50",
                  "netmask": "255.255.255.0", "gateway": "192.168.0.1",
                  "dns": ["192.168.0.1", "2001:4860:4860::8888"]}
        profile = self.profile(config)
        self.assertEqual(profile["ipv4"]["method"], "manual")
        self.assertEqual(profile["ipv4"]["address1"], "192.168.0.50/24")
        self.assertEqual(profile["ipv4"]["gateway"], "192.168.0.1")
        self.assertEqual(profile["ipv4"]["dns"], "192.168.0.1;")
        self.assertEqual(profile["ipv6"]["dns"], "2001:4860:4860::8888;")
        self.assertEqual(profile["connection"]["interface-name"], "enp1s0")
        self.assertEqual(self.applier.apply_network(config)["network"], "connected")
        self.assertIn(("nmcli", "--wait", "30", "connection", "up", "uuid",
                       settings.PROFILE_UUIDS["wired"], "ifname", "enp1s0"), self.commands.calls)

    def test_dhcp_does_not_inherit_stale_static_addresses_or_dns(self):
        profile = self.profile({"dhcp": True, "ip": "192.168.0.50", "hostname": "photo-kiosk-01"})
        self.assertEqual(profile["ipv4"]["method"], "auto")
        self.assertEqual(profile["ipv4"]["dhcp-hostname"], "photo-kiosk-01")
        self.assertNotIn("address1", profile["ipv4"])
        self.assertNotIn("dns", profile["ipv4"])
        self.assertNotIn("ignore-auto-dns", profile["ipv6"])

    def test_wifi_secrets_are_private_and_never_appear_in_command_arguments(self):
        marker = self.root / "must-not-be-created"
        password = f"$(touch {marker})"
        config = {"connection": "wifi", "dhcp": True, "wifi_ssid": "Фото;[test]",
                  "wifi_password": password, "wifi_security": "wpa-psk"}
        self.applier.apply_network(config)
        path = self.paths.nm / "kiosk-wifi.nmconnection"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        profile = configparser.ConfigParser(interpolation=None)
        profile.read(path)
        ssid_bytes = bytes(int(x) for x in profile["wifi"]["ssid"].split(";") if x)
        self.assertEqual(ssid_bytes.decode(), config["wifi_ssid"])
        self.assertEqual(profile["wifi-security"]["psk"], settings.keyfile_string(password))
        arguments = repr(self.commands.calls)
        self.assertNotIn(password, arguments)
        self.assertNotIn(config["wifi_ssid"], arguments)
        self.assertFalse(marker.exists())

    def test_open_wifi_is_explicit_and_has_no_password_section(self):
        profile = self.profile({"connection": "wifi", "wifi_ssid": "Guest",
                                "wifi_security": "open"}, "wlan0")
        self.assertNotIn("wifi-security", profile)
        with self.assertRaises(settings.SettingsError):
            self.profile({"connection": "wifi", "wifi_ssid": "Guest"}, "wlan0")

    def test_interface_selection_prefers_connected_then_carrier_and_honors_explicit_choice(self):
        self.commands.devices = "enp1s0:ethernet:disconnected\nenp2s0:ethernet:disconnected\nwlan0:wifi:connected\n"
        carrier = self.paths.sysnet / "enp2s0/carrier"
        carrier.parent.mkdir(parents=True)
        carrier.write_text("1\n")
        self.assertEqual(self.applier.choose_interface({}), "enp2s0")
        self.assertEqual(self.applier.choose_interface({"network_interface": "enp1s0"}), "enp1s0")
        with self.assertRaises(settings.SettingsError):
            self.applier.choose_interface({"network_interface": "wlan0"})
        self.commands.devices = "enp1s0:ethernet:connected\nenp2s0:ethernet:disconnected\n"
        self.assertEqual(self.applier.choose_interface({}), "enp1s0")

    def test_reapplying_active_identical_network_does_not_interrupt_it(self):
        config = {"connection": "wired", "dhcp": True}
        self.applier.apply_network(config)
        self.commands.calls.clear()
        self.commands.active = settings.PROFILE_UUIDS["wired"] + ":enp1s0\n"
        self.assertEqual(self.applier.apply_network(config)["network"], "unchanged")
        self.assertFalse(any("up" in call or "load" in call for call in self.commands.calls))

    def test_failed_network_change_restores_previous_profile_and_reactivation_is_bounded(self):
        self.applier.apply_network({"dhcp": True})
        profile = self.paths.nm / "kiosk-wired.nmconnection"
        previous = profile.read_bytes()
        self.commands.active = settings.PROFILE_UUIDS["wired"] + ":enp1s0\n"
        self.commands.fail_activation = True
        with self.assertRaises(settings.SettingsError):
            self.applier.apply_network({"dhcp": False, "ip": "192.168.0.50", "gateway": "192.168.0.1"})
        self.assertEqual(profile.read_bytes(), previous)
        self.assertIn(("nmcli", "--wait", "15", "connection", "up", "uuid",
                       settings.PROFILE_UUIDS["wired"], "ifname", "enp1s0"), self.commands.calls)

    def test_offline_first_boot_keeps_valid_profile_for_later_autoconnect(self):
        self.commands.fail_activation = True
        with self.assertRaisesRegex(settings.SettingsError, "autoconnect"):
            self.applier.apply_network({"dhcp": True})
        path = self.paths.nm / "kiosk-wired.nmconnection"
        self.assertIn("autoconnect=true", path.read_text())

    def test_invalid_network_values_cannot_become_settings_or_commands(self):
        bad = ({"dhcp": "no"}, {"dhcp": False, "ip": "192.168.0.0"},
               {"dhcp": False, "ip": "192.168.0.10", "gateway": "192.168.1.1"},
               {"dns": ["1.1.1.1\n[connection]"]}, {"network_interface": "eth0;reboot"},
               {"connection": "wifi", "wifi_ssid": "x\n[connection]", "wifi_password": "password"})
        for config in bad:
            with self.subTest(config=config), self.assertRaises(settings.SettingsError):
                self.applier.apply_network(config)
        self.assertFalse(self.paths.nm.exists())

    def test_timezone_uses_nixos_zoneinfo_and_rejects_traversal_or_wrong_files(self):
        self.applier.apply_timezone({"timezone": "Asia/Vladivostok"})
        target = self.paths.zoneinfo / "Asia/Vladivostok"
        self.assertEqual(self.paths.localtime.resolve(), target)
        (self.paths.zoneinfo / "not-a-zone").write_text("not TZif")
        for value in ("../passwd", "/etc/passwd", "Asia/Missing", "not-a-zone"):
            with self.subTest(timezone=value), self.assertRaises(settings.SettingsError):
                self.applier.apply_timezone({"timezone": value})
            self.assertEqual(self.paths.localtime.resolve(), target)

    def test_hostname_and_timezone_apply_with_default_ssh_closed(self):
        result = self.applier.apply_system({"hostname": "photo-kiosk-01", "timezone": "Asia/Vladivostok"})
        self.assertEqual(result["ssh"], "disabled")
        self.assertIn(("hostnamectl", "set-hostname", "photo-kiosk-01"), self.commands.calls)
        self.assertFalse(any("ACCEPT" in call for call in self.commands.calls))
        with self.assertRaises(settings.SettingsError):
            settings.hostname({"hostname": "kiosk; reboot"})

    def test_ssh_requires_key_before_starting_or_opening_the_port(self):
        for value in ("", "ssh-ed25519 invalid", 'command="reboot" ' + PUBLIC_KEY):
            self.commands.calls.clear()
            with self.subTest(key=value), self.assertRaises(settings.SettingsError):
                self.applier.apply_ssh({"admin_ssh": True, "admin_ssh_key": value})
            self.assertFalse(any("ACCEPT" in call or "restart" in call for call in self.commands.calls))
            self.assertFalse(self.paths.ssh_enabled.exists())
        self.commands.fail_key = True
        with self.assertRaises(settings.SettingsError):
            self.applier.apply_ssh({"admin_ssh": True, "admin_ssh_key": PUBLIC_KEY})
        self.assertFalse(self.paths.ssh_enabled.exists())

    def test_ssh_enable_is_key_only_and_disable_closes_port_and_sessions(self):
        config = {"admin_ssh": True, "admin_ssh_key": PUBLIC_KEY, "admin_ssh_port": 2222}
        previous_umask = os.umask(0o077)
        try:
            self.assertEqual(self.applier.apply_ssh(config), "enabled")
        finally:
            os.umask(previous_umask)
        self.assertEqual(self.paths.runtime.stat().st_mode & 0o777, 0o755)
        self.assertEqual(self.paths.ssh_key.parent.stat().st_mode & 0o777, 0o755)
        self.assertEqual(self.paths.ssh_key.stat().st_mode & 0o777, 0o644)
        self.assertEqual(self.paths.ssh_config.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.applier.authorized_port(), 2222)
        daemon = self.paths.ssh_config.read_text()
        for required in ("AllowUsers admin", "AuthenticationMethods publickey",
                         "PasswordAuthentication no", "PermitRootLogin no", "AllowTcpForwarding no"):
            self.assertIn(required, daemon)
        accepted = [call for call in self.commands.calls if "ACCEPT" in call]
        self.assertEqual(len(accepted), 2)
        self.assertTrue(all(call[call.index("--dport") + 1] == "2222" for call in accepted))
        self.commands.calls.clear()
        self.applier.apply_ssh({"admin_ssh": False})
        self.assertFalse(any("ACCEPT" in call for call in self.commands.calls))
        self.assertIn(("systemctl", "stop", settings.SERVICE), self.commands.calls)
        self.assertFalse(self.paths.ssh_enabled.exists())
        self.assertFalse(self.paths.ssh_key.exists())

    def test_ssh_daemon_failure_revokes_marker_keys_and_firewall_permission(self):
        self.commands.fail_start = True
        with self.assertRaises(settings.SettingsError):
            self.applier.apply_ssh({"admin_ssh": True, "admin_ssh_key": PUBLIC_KEY})
        self.assertFalse(self.paths.ssh_enabled.exists())
        self.assertFalse(self.paths.ssh_key.exists())
        self.assertIn(("systemctl", "stop", settings.SERVICE), self.commands.calls)
        final_flush = [call for call in self.commands.calls if "-F" in call][-2:]
        self.assertEqual({call[0] for call in final_flush}, {"iptables", "ip6tables"})

    def test_unchanged_ssh_does_not_disconnect_current_admin_session(self):
        config = {"admin_ssh": True, "admin_ssh_key": PUBLIC_KEY}
        self.applier.apply_ssh(config)
        self.commands.calls.clear()
        self.commands.ssh_active = True
        self.assertEqual(self.applier.apply_ssh(config), "unchanged")
        self.assertFalse(any("restart" in call or "stop" in call for call in self.commands.calls))

    def test_firewall_reloads_ignore_untrusted_markers_and_never_open_other_ports(self):
        settings.atomic_write(self.paths.ssh_enabled, "2222\n", mode=0o666)
        self.applier.apply_firewall()
        self.assertFalse(any("ACCEPT" in call for call in self.commands.calls))
        self.paths.ssh_enabled.chmod(0o600)
        self.commands.calls.clear()
        self.applier.apply_firewall()
        self.assertEqual(len([call for call in self.commands.calls if "ACCEPT" in call]), 2)
        self.paths.ssh_enabled.unlink()
        self.paths.ssh_enabled.symlink_to(self.root / "nonexistent")
        self.assertIsNone(self.applier.authorized_port())

    def test_private_input_refuses_public_permissions_foreign_owners_and_symlinks(self):
        path = self.root / "private.json"
        settings.atomic_write(path, json.dumps({"dhcp": True}))
        self.assertEqual(settings.private_json(path, required_uid=os.getuid()), {"dhcp": True})
        with self.assertRaises(settings.SettingsError):
            settings.private_json(path, required_uid=os.getuid() + 1)
        path.chmod(0o644)
        with self.assertRaises(settings.SettingsError):
            settings.private_json(path, required_uid=os.getuid())
        link = self.root / "link.json"
        link.symlink_to(path)
        with self.assertRaises(settings.SettingsError):
            settings.private_json(link, required_uid=os.getuid())
        with mock.patch.object(settings.os, "geteuid", return_value=1000), mock.patch("sys.stderr", new=io.StringIO()):
            self.assertEqual(settings.main(["network", "--config", str(path)]), 1)

    @unittest.skipUnless(shutil.which("ssh-keygen"), "OpenSSH key parser is not installed")
    def test_real_openssh_parser_accepts_complete_key_and_rejects_truncated_blob(self):
        keyfile = self.root / "test.pub"
        keyfile.write_text(PUBLIC_KEY + "\n")
        self.assertEqual(settings.command("ssh-keygen", "-l", "-f", str(keyfile)).returncode, 0)
        truncated = struct.pack(">I", 11) + b"ssh-ed25519" + struct.pack(">I", 32) + b"short"
        keyfile.write_text("ssh-ed25519 " + base64.b64encode(truncated).decode() + "\n")
        with self.assertRaises(settings.SettingsError):
            settings.command("ssh-keygen", "-l", "-f", str(keyfile))


if __name__ == "__main__":
    unittest.main()
