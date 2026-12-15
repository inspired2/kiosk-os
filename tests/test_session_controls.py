"""Exercise session lifetime, clock boundaries and generated kiosk controls.

No GUI is simulated as proof of display behavior: actual Wayland/GTK checks
remain part of kiosk acceptance. Process groups here contain disposable test
children, while schedule commands are captured instead of rebooting the host.
"""

from datetime import datetime, timezone
import importlib.util
import os
from pathlib import Path
import signal
import stat
import sys
import tempfile
import textwrap
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from kiosk_session import (BrowserProcess, IdleState, SessionOptions, display_is_open,
                           generate_sway_config, installer_options)

spec = importlib.util.spec_from_file_location("kiosk_reboot_schedule", ROOT / "scripts/kiosk-reboot-schedule.py")
reboot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reboot)


class SessionConfiguration(unittest.TestCase):
    def test_keyboard_cursor_and_kiosk_only_config(self):
        options = SessionOptions.from_config({"hide_mouse": 5, "keyboard_switch": "alt_shift"})
        text = generate_sway_config(options, "/nix/store/test/bin/ui",
                                    "/run/kiosk/effective.json", "/run/kiosk-session")
        self.assertIn('input type:keyboard xkb_layout "ru,us"', text)
        self.assertIn('input type:keyboard xkb_options "grp:alt_shift_toggle"', text)
        self.assertIn("seat * hide_cursor 5000", text)
        self.assertIn("popup_during_fullscreen smart", text)
        self.assertIn('for_window [shell="xdg_shell"] border none, fullscreen enable', text)
        for number in range(1, 13):
            self.assertIn(f"bindsym --locked --inhibited Ctrl+Alt+F{number} nop", text)
            self.assertIn(f"bindsym --locked --inhibited XF86Switch_VT_{number} nop", text)
        self.assertFalse(any(line.startswith("include ") for line in text.splitlines()))
        bindings = [line for line in text.splitlines() if line.startswith("bindsym ")]
        self.assertEqual(len(bindings), 24)
        self.assertTrue(all(line.endswith(" nop") for line in bindings))
        self.assertEqual(len([line for line in text.splitlines() if line.startswith("exec ")]), 1)

    def test_single_layout_has_no_unused_group_switch(self):
        options = SessionOptions.from_config({"primary_keyboard_layout": "us", "secondary_keyboard_layout": ""})
        text = generate_sway_config(options, "/nix/store/test/bin/ui", "/run/config.json", "/run/session")
        self.assertIn('xkb_layout "us"', text)
        self.assertIn('xkb_options ""', text)

    def test_config_data_cannot_inject_compositor_commands(self):
        for data in ({"primary_keyboard_layout": 'ru"; exec sh'},
                     {"keyboard_switch": "win_space; exec sh"},
                     {"hide_mouse": "0; exec sh"},
                     {"display_on": "09:00\nexec sh", "display_off": "21:00"}):
            with self.subTest(data=data), self.assertRaises(ValueError):
                SessionOptions.from_config(data)
        with self.assertRaises(ValueError):
            generate_sway_config(SessionOptions(), "/tmp/program;sh", "/run/config", "/run/session")

    def test_installer_disables_customer_reset_and_screen_actions(self):
        customer = SessionOptions.from_config({"session_idle": 10, "dpms_idle": 15,
                                               "display_on": "09:00", "display_off": "21:00",
                                               "hide_mouse": 5})
        installer = installer_options(customer, True)
        self.assertEqual(installer.session_idle, 0)
        self.assertEqual(installer.dpms_idle, 0)
        self.assertEqual(installer.hide_mouse, 0)
        self.assertFalse(installer.end_session_button)
        self.assertEqual((installer.display_on, installer.display_off), ("", ""))
        self.assertEqual(installer.primary_keyboard_layout, "ru")
        self.assertIs(installer_options(customer, False), customer)


class IdleAndHours(unittest.TestCase):
    def test_warning_grace_and_activity_cancel(self):
        state = IdleState(SessionOptions(session_idle=10, session_warning=60))
        state.idle(600)
        self.assertEqual(state.remaining(600), 60)
        self.assertEqual(state.remaining(659.2), 1)
        self.assertEqual(state.remaining(660), 0)
        state.activity()
        self.assertIsNone(state.remaining(700))
        self.assertFalse(state.session_idle)
        state.idle(1300)
        self.assertEqual(state.remaining(1300), 60)

    def test_browser_reset_does_not_restart_the_screen_idle_clock(self):
        state = IdleState(SessionOptions(session_idle=10, dpms_idle=15))
        state.display_idle = True
        state.idle(600)
        midday = datetime(2026, 12, 15, 2, tzinfo=timezone.utc)
        self.assertTrue(state.screen_on(midday), "warning wakes an idle-sleeping screen")
        state.browser_reset()
        self.assertFalse(state.screen_on(midday))
        self.assertTrue(state.display_idle)
        self.assertTrue(state.session_idle)
        state.idle(1000)
        self.assertIsNone(state.warning_deadline, "a fresh unattended browser is not reset repeatedly")
        state.activity()
        self.assertTrue(state.screen_on(midday))

    def test_hours_use_configured_timezone_and_exact_boundaries(self):
        options = SessionOptions(display_on="09:00", display_off="21:00", timezone="Asia/Vladivostok")
        for hour, minute, expected in ((22, 59, False), (23, 0, True), (10, 59, True), (11, 0, False)):
            with self.subTest(utc=(hour, minute)):
                now = datetime(2026, 12, 15, hour, minute, tzinfo=timezone.utc)
                self.assertEqual(display_is_open(options, now), expected)

    def test_overnight_hours_and_closed_screen_warning(self):
        options = SessionOptions(display_on="21:00", display_off="09:00", timezone="Asia/Vladivostok",
                                 session_idle=10)
        for hour, expected in ((10, False), (11, True), (22, True), (23, False)):
            with self.subTest(utc=hour):
                self.assertEqual(display_is_open(options, datetime(2026, 12, 15, hour,
                                                                  tzinfo=timezone.utc)), expected)
        state = IdleState(options)
        state.idle(600)
        self.assertFalse(state.screen_on(datetime(2026, 12, 15, 23, tzinfo=timezone.utc)))


class BrowserSupervision(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="kiosk-controls-test-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.runtime = self.base / "runtime"
        self.runtime.mkdir(mode=0o700)
        self.home = self.base / "home"
        self.home.mkdir()
        self.usb = self.base / "usb"
        self.usb.mkdir()
        (self.usb / "photo.jpg").write_text("customer original")
        (self.home / "USB").symlink_to(self.usb)
        (self.home / "persistent-state").write_text("must not change")

    def executable(self, body):
        path = self.base / "launcher"
        path.write_text(f"#!{sys.executable}\n" + textwrap.dedent(body))
        path.chmod(0o700)
        return str(path)

    def wait_exit(self, browser, *, clock=None):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            result = browser.poll(clock)
            if result is not None:
                return result
            time.sleep(0.01)
        self.fail("browser process did not exit")

    def wait_file(self, path):
        deadline = time.monotonic() + 3
        while not path.exists():
            if time.monotonic() > deadline:
                self.fail("test process did not start")
            time.sleep(0.01)

    def process_is_running(self, pid):
        stat_file = Path(f"/proc/{pid}/stat")
        try:
            return stat_file.read_text().split(") ", 1)[1][0] != "Z"
        except FileNotFoundError:
            return False

    def test_two_browser_runs_have_private_distinct_clean_roots(self):
        report = self.base / "reports"
        launcher = self.executable('''
            import os
            from pathlib import Path
            root = Path(os.environ["RUNTIME_DIRECTORY"])
            assert list(root.iterdir()) == []
            assert (Path(os.environ["HOME"]) / "USB/photo.jpg").read_text() == "customer original"
            (root / "selected-photos").write_text("private photo selection")
            with open(os.environ["TEST_REPORT"], "a") as out:
                out.write(str(root) + "\\n")
        ''')
        browser = BrowserProcess(launcher, self.runtime,
                                 env=os.environ | {"HOME": str(self.home), "TEST_REPORT": str(report)})
        self.addCleanup(browser.close)
        roots = []
        for _ in range(2):
            browser.start()
            roots.append(browser.directory)
            self.assertEqual(stat.S_IMODE(browser.directory.stat().st_mode), 0o700)
            self.assertEqual(self.wait_exit(browser), 0)
            self.assertFalse(roots[-1].exists())
        self.assertNotEqual(*roots)
        self.assertEqual((self.home / "persistent-state").read_text(), "must not change")
        self.assertEqual((self.usb / "photo.jpg").read_text(), "customer original")

    def test_normal_launcher_exit_kills_leftover_child_before_cleanup(self):
        report = self.base / "child.pid"
        launcher = self.executable('''
            import os, subprocess, sys
            from pathlib import Path
            root = Path(os.environ["RUNTIME_DIRECTORY"])
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
            Path(os.environ["TEST_REPORT"]).write_text(str(child.pid))
            (root / "private-cache").write_text("must be removed")
        ''')
        browser = BrowserProcess(launcher, self.runtime, env=os.environ | {"TEST_REPORT": str(report)})
        self.addCleanup(browser.close)
        browser.start()
        root = browser.directory
        self.assertEqual(self.wait_exit(browser), 0)
        child = int(report.read_text())
        deadline = time.monotonic() + 2
        while self.process_is_running(child) and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertFalse(self.process_is_running(child))
        self.assertFalse(root.exists())

    def test_forced_reset_kills_uncooperative_group_and_only_its_directory(self):
        ready = self.base / "ready"
        unrelated = self.runtime / "unrelated"
        unrelated.mkdir()
        (unrelated / "keep").write_text("unrelated")
        launcher = self.executable('''
            import os, signal, time
            from pathlib import Path
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            root = Path(os.environ["RUNTIME_DIRECTORY"])
            (root / "private-photo-state").write_text("discard")
            Path(os.environ["TEST_READY"]).write_text("ready")
            while True:
                time.sleep(0.1)
        ''')
        browser = BrowserProcess(launcher, self.runtime, env=os.environ | {"TEST_READY": str(ready)})
        self.addCleanup(browser.close)
        browser.start()
        root = browser.directory
        self.wait_file(ready)
        browser.request_reset(0)
        self.assertEqual(self.wait_exit(browser, clock=4), -signal.SIGKILL)
        self.assertFalse(root.exists())
        self.assertEqual((unrelated / "keep").read_text(), "unrelated")


class RebootSchedule(unittest.TestCase):
    def test_timer_has_explicit_zone_and_does_not_replay_missed_boot_time(self):
        unit = reboot.timer_text({"reboot_at": "04:30", "timezone": "Asia/Vladivostok"})
        self.assertIn("OnCalendar=*-*-* 04:30:00 Asia/Vladivostok", unit)
        self.assertIn("Persistent=false", unit)
        self.assertIn("Unit=kiosk-scheduled-reboot.service", unit)
        self.assertNotIn("OnBootSec", unit)
        for data in ({"reboot_at": "04:30\nUnit=other.service"},
                     {"reboot_at": "24:00"},
                     {"reboot_at": "04:30", "timezone": "UTC\n[Service]"}):
            with self.subTest(data=data), self.assertRaises(ValueError):
                reboot.timer_text(data)

    def test_update_and_disable_timer_are_applied_to_fixed_unit_only(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            calls = []
            run = lambda command, **kwargs: calls.append(command)
            reboot.apply_schedule({"reboot_at": "04:30", "timezone": "UTC"}, directory,
                                  "/trusted/systemctl", run=run)
            self.assertEqual(calls, [["/trusted/systemctl", "daemon-reload"],
                                     ["/trusted/systemctl", "start", reboot.TIMER]])
            self.assertEqual(stat.S_IMODE((directory / reboot.TIMER).stat().st_mode), 0o644)
            calls.clear()
            reboot.apply_schedule({"reboot_at": ""}, directory, "/trusted/systemctl", run=run)
            self.assertFalse((directory / reboot.TIMER).exists())
            self.assertEqual(calls, [["/trusted/systemctl", "stop", reboot.TIMER],
                                     ["/trusted/systemctl", "daemon-reload"]])

    def test_installer_blocks_reboot(self):
        with tempfile.TemporaryDirectory() as temporary:
            override, installing = Path(temporary) / "override", Path(temporary) / "installing"
            calls = []
            run = lambda command, **kwargs: calls.append(command)
            for marker in (override, installing):
                marker.touch()
                self.assertFalse(reboot.maintenance_reboot("/trusted/systemctl", override, installing, run=run))
                marker.unlink()
                self.assertEqual(calls, [])
            self.assertTrue(reboot.maintenance_reboot("/trusted/systemctl", override, installing, run=run))
            self.assertEqual(calls, [["/trusted/systemctl", "reboot"]])


if __name__ == "__main__":
    unittest.main()
