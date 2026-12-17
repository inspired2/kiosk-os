import importlib.util
import os
from pathlib import Path
import stat
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/kiosk-boot-diagnostics.py"
SPEC = importlib.util.spec_from_file_location("kiosk_boot_diagnostics", SCRIPT)
diagnostics = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(diagnostics)


class ConfigAndOutputTests(unittest.TestCase):
    def test_only_literal_local_setting_enables_capture(self):
        for data in (b"", b"#boot_diagnostics=yes\n", b"boot_diagnostics=no\n",
                     b"other_boot_diagnostics=yes\n", b"kiosk_config=https://remote/?boot_diagnostics=yes\n",
                     b"boot_diagnostics=$(touch /tmp/not-executed)\n",
                     b"boot_diagnostics=yes # comment\n", b"boot_diagnostics=YES\n",
                     b"boot_diagnostics=yes\nboot_diagnostics=no\n"):
            with self.subTest(data=data):
                self.assertFalse(diagnostics.opted_in(data))
        self.assertTrue(diagnostics.opted_in(
            b"\xef\xbb\xbf  # ignored\r\n boot_diagnostics = yes \r\n"
            b"wifi_password=unused'quote\r\n"))
        self.assertFalse(diagnostics.opted_in(b"boot_diagnostics=yes\n" + b"x" * diagnostics.MAX_CONFIG))

    def test_urls_keys_and_serials_are_redacted(self):
        text = ("Visit https://example.invalid/?password=secret then file:///home/kiosk/photo.jpg\n"
                "SerialNumber: hardware-secret\nID_SERIAL_SHORT=private-value\n"
                "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEXAMPLE alice\n"
                "drm: renderer initialization failed\n")
        report = diagnostics.redact(text)
        for private in ("example.invalid", "password=secret", "/home/kiosk", "hardware-secret",
                        "private-value", "AAAAC3", "alice"):
            self.assertNotIn(private, report)
        self.assertIn("renderer initialization failed", report)

    def test_report_and_subprocess_output_have_hard_size_limits(self):
        report = diagnostics.add_report(b"", "x" * (diagnostics.MAX_REPORT + 100))
        self.assertEqual(len(report), diagnostics.MAX_REPORT)
        self.assertTrue(report.endswith(diagnostics.TRUNCATED))
        self.assertEqual(diagnostics.add_report(report, "more"), report)
        code, output = diagnostics.run_command(
            [sys.executable, "-c", "import os; os.write(1, b'x' * 100000)"],
            timeout=2, limit=1024)
        self.assertNotEqual(code, 0)
        self.assertIn("output limit reached", output)
        self.assertLess(len(output), 1100)

    def test_stalled_subprocess_is_bounded(self):
        started = time.monotonic()
        code, output = diagnostics.run_command(
            [sys.executable, "-c", "import time; time.sleep(10)"], timeout=0.1, limit=1024)
        self.assertNotEqual(code, 0)
        self.assertIn("timed out", output)
        self.assertLess(time.monotonic() - started, 2)

    def test_atomic_output_replaces_only_the_named_regular_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            (base / "photo.jpg").write_bytes(b"customer image")
            (base / "boot.txt").write_text("old boot")
            diagnostics.atomic_write(base, "boot.txt", b"new boot")
            self.assertEqual((base / "boot.txt").read_bytes(), b"new boot")
            self.assertEqual((base / "photo.jpg").read_bytes(), b"customer image")
            self.assertEqual(stat.S_IMODE((base / "boot.txt").stat().st_mode), 0o600)
            self.assertEqual(sorted(p.name for p in base.iterdir()), ["boot.txt", "photo.jpg"])
            (base / "boot.txt").unlink()
            (base / "boot.txt").symlink_to(base / "photo.jpg")
            with self.assertRaises(diagnostics.DiagnosticError):
                diagnostics.atomic_write(base, "boot.txt", b"overwrite")
            self.assertEqual((base / "photo.jpg").read_bytes(), b"customer image")

    def test_symlink_output_directory_is_refused(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            (base / "target").mkdir(mode=0o700)
            (base / "link").symlink_to(base / "target", target_is_directory=True)
            with self.assertRaises(OSError):
                diagnostics.atomic_write(base / "link", "boot.txt", b"unsafe")
            self.assertEqual(list((base / "target").iterdir()), [])


class FakeVolume:
    def __init__(self, base):
        self.args = diagnostics.parser().parse_args([
            "prepare", "--state-dir", str(base / "state"), "--device", str(base / "device"),
            "--version-file", str(base / "version"), "--build-id-file", str(base / "build"),
            *[arg for name in ("mount", "umount", "udevadm", "systemctl", "journalctl", "lspci", "ps")
              for arg in ("--" + name, "/tools/" + name)],
        ])
        self.config = b"homepage=https://private.example\nboot_diagnostics=yes\n"
        self.entries = []
        self.commands = []
        self.device_present = True
        self.rw_fails = False
        self.unmount_fails = False
        self.real_stat = os.stat
        self.collector = diagnostics.Diagnostics(self.args, runner=self.run,
                                                mount_reader=lambda: self.entries[:])
        (base / "version").write_text("1.1.0\n")
        (base / "build").write_text('{"projectRevision":"test-revision"}\n')

    def device_stat(self, path, *args, **kwargs):
        if str(path) == self.args.device:
            if not self.device_present:
                raise FileNotFoundError(path)
            return SimpleNamespace(st_mode=stat.S_IFBLK | 0o600, st_rdev=os.makedev(8, 3))
        return self.real_stat(path, *args, **kwargs)

    def run(self, command, **kwargs):
        self.commands.append((command, kwargs))
        name = Path(command[0]).name
        if name == "mount":
            options = command[command.index("-o") + 1]
            if self.rw_fails and options.startswith("rw,"):
                return 1, "not writable"
            self.entries = [(str(self.collector.mountpoint), "8:3", "vfat")]
            (self.collector.mountpoint / "kiosk.conf").write_bytes(self.config)
        elif name == "umount":
            if self.unmount_fails:
                return 1, "busy"
            self.entries = []
        elif name in ("journalctl", "lspci", "ps", "systemctl"):
            return 0, "sample state https://secret.invalid/?token=private\n"
        return 0, ""

    def prepare(self):
        with mock.patch.object(diagnostics.os, "stat", side_effect=self.device_stat):
            return self.collector.prepare()

    def tool_names(self):
        return [Path(command[0]).name for command, unused in self.commands]


class PreparationAndCaptureTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.volume = FakeVolume(self.base)

    def test_missing_device_never_mounts_and_clears_stale_optin(self):
        state = self.volume.collector.state
        state.mkdir(mode=0o700)
        diagnostics.atomic_write(state, "enabled", b"yes\n")
        diagnostics.atomic_write(state, "local-config", b"old secret")
        self.volume.device_present = False
        self.assertFalse(self.volume.prepare())
        self.assertEqual(self.volume.tool_names(), ["udevadm"])
        self.assertFalse((state / "enabled").exists())
        self.assertFalse((state / "local-config").exists())

    def test_disabled_setting_only_mounts_readonly_then_unmounts(self):
        self.volume.config = b"boot_diagnostics=no\n"
        self.assertFalse(self.volume.prepare())
        self.assertEqual(self.volume.tool_names(), ["udevadm", "mount", "umount"])
        mount = self.volume.commands[1][0]
        self.assertEqual(mount[mount.index("-o") + 1],
                         "ro,nosuid,nodev,noexec,uid=0,gid=0,umask=077")
        self.assertEqual(self.volume.entries, [])
        self.assertFalse((self.volume.collector.state / "enabled").exists())
        self.assertFalse((self.volume.collector.mountpoint / "KIOSK_DIAGNOSTICS").exists())

    def test_optin_snapshots_exact_config_and_replaces_previous_report(self):
        self.volume.config = b"\xef\xbb\xbfboot_diagnostics=yes\r\npassword=do-not-log'\r\n"
        self.assertTrue(self.volume.prepare())
        state = self.volume.collector.state
        report_file = self.volume.collector.mountpoint / "KIOSK_DIAGNOSTICS/boot.txt"
        self.assertEqual(self.volume.tool_names(), ["udevadm", "mount", "umount", "mount"])
        self.assertEqual((state / "local-config").read_bytes(), self.volume.config)
        self.assertEqual(stat.S_IMODE((state / "local-config").stat().st_mode), 0o600)
        self.assertEqual((state / "enabled").read_bytes(), b"yes\n")
        checkpoint = report_file.read_text()
        self.assertIn("stage=prepared", checkpoint)
        self.assertIn("test-revision", checkpoint)
        self.assertNotIn("do-not-log", checkpoint)
        report_file.write_text("previous boot should disappear")
        self.volume.collector.cleanup()
        self.assertTrue(self.volume.prepare())
        self.assertNotIn("previous boot", report_file.read_text())

    def test_failed_rw_mount_removes_snapshot_and_flag(self):
        self.volume.rw_fails = True
        with self.assertRaises(diagnostics.DiagnosticError):
            self.volume.prepare()
        state = self.volume.collector.state
        self.assertFalse((state / "enabled").exists())
        self.assertFalse((state / "local-config").exists())
        self.assertFalse((state / "mount-state").exists())
        self.assertEqual(self.volume.entries, [])

    def test_existing_unrelated_mount_is_not_changed(self):
        self.volume.entries = [("/other/mount", "8:3", "vfat")]
        with self.assertRaises(diagnostics.DiagnosticError):
            self.volume.prepare()
        self.assertEqual(self.volume.tool_names(), ["udevadm"])
        self.assertEqual(self.volume.entries, [("/other/mount", "8:3", "vfat")])

    def test_collection_caps_commands_redacts_and_preserves_loader_snapshot(self):
        self.assertTrue(self.volume.prepare())
        state = self.volume.collector.state
        with mock.patch.object(self.volume.collector, "graphics", return_value="card0: connected"):
            self.volume.collector.collect(intervals=(0, 0, 0))
        report = (self.volume.collector.mountpoint / "KIOSK_DIAGNOSTICS/boot.txt").read_text()
        self.assertEqual(report.count("=== snapshot"), 3)
        self.assertIn("Capture complete", report)
        self.assertNotIn("secret.invalid", report)
        self.assertNotIn("private.example", report)
        self.assertLessEqual(len(report.encode()), diagnostics.MAX_REPORT)
        self.assertEqual(self.volume.entries, [])
        self.assertTrue((state / "enabled").exists())
        self.assertEqual((state / "local-config").read_bytes(), self.volume.config)
        self.assertFalse((state / "mount-state").exists())
        self.volume.collector.cleanup()  # ExecStopPost is harmless after collect.
        graphics_queries = [(command, options) for command, options in self.volume.commands
                            if any(arg.startswith("--grep=") for arg in command)]
        self.assertEqual(len(graphics_queries), 3)
        for command, options in graphics_queries:
            self.assertIn("--dmesg", command)
            self.assertIn("--lines=300", command)
            self.assertEqual(options["limit"], 32768)
        for command, options in self.volume.commands:
            self.assertTrue(Path(command[0]).is_absolute())
            self.assertLessEqual(options["timeout"], 4)
            self.assertLessEqual(options["limit"], 98304)
            if Path(command[0]).name == "journalctl":
                self.assertNotIn("kiosk-config-fetcher.service", command)
            if Path(command[0]).name == "ps":
                self.assertEqual(command[-1], "pid=,ppid=,stat=,comm=")

    def test_collection_failure_still_unmounts_and_retains_snapshot(self):
        self.assertTrue(self.volume.prepare())
        with mock.patch.object(self.volume.collector, "write_report", side_effect=OSError("full")):
            with self.assertRaises(OSError):
                self.volume.collector.collect(intervals=(0,))
        self.assertEqual(self.volume.entries, [])
        self.assertTrue((self.volume.collector.state / "local-config").exists())

    def test_cleanup_retries_own_busy_mount_but_never_unmounts_another(self):
        self.assertTrue(self.volume.prepare())
        self.volume.unmount_fails = True
        self.assertFalse(self.volume.collector.cleanup())
        self.assertTrue((self.volume.collector.state / "mount-state").exists())
        before = len(self.volume.commands)
        self.volume.entries = [(str(self.volume.collector.mountpoint), "8:9", "vfat")]
        with self.assertRaises(diagnostics.DiagnosticError):
            self.volume.collector.cleanup()
        self.assertEqual(len(self.volume.commands), before)
        with self.assertRaises(diagnostics.DiagnosticError):
            self.volume.collector.write_report(b"do not write to unrelated volume")
        self.volume.entries = [(str(self.volume.collector.mountpoint), "8:3", "vfat")]
        self.volume.unmount_fails = False
        self.assertTrue(self.volume.collector.cleanup())
        self.assertTrue(self.volume.collector.cleanup())

    def test_capture_is_noop_without_optin(self):
        self.volume.collector.collect(intervals=(0,))
        self.assertEqual(self.volume.commands, [])


if __name__ == "__main__":
    unittest.main()
