"""Exercise real portal/browser process supervision without a GUI or D-Bus.

Small child programs substitute for the unavailable Wayland/D-Bus services.
Readiness ordering, errors, signals and descendant cleanup are real processes.
"""

import importlib.util
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import textwrap
import threading
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "kiosk_picker_session", ROOT / "scripts/kiosk-picker-session.py")
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class PickerSession(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="kiosk-picker-session-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.child = self.root / "child.py"
        self.child.write_text(textwrap.dedent(r'''
            import json
            import os
            from pathlib import Path
            import signal
            import subprocess
            import sys
            import time

            kind, directory, mode = sys.argv[1:]
            root = Path(directory)
            (root / (kind + '.pid')).write_text(str(os.getpid()))
            if mode == 'ignore-term':
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
            if mode == 'fail':
                raise SystemExit(4)
            if mode != 'not-ready':
                time.sleep(0.02)
                (root / (kind + '.ready')).write_text('yes')
            if kind == 'browser':
                (root / 'browser-start.json').write_text(json.dumps({
                    'backend_ready': (root / 'backend.ready').exists(),
                    'frontend_ready': (root / 'frontend.ready').exists(),
                }))
                if mode == 'descendant':
                    subprocess.Popen([sys.executable, __file__, 'grandchild',
                                      directory, 'ignore-term'])
                    end = time.monotonic() + 1
                    while not (root / 'grandchild.ready').exists():
                        if time.monotonic() > end:
                            raise SystemExit(80)
                        time.sleep(0.005)
                    raise SystemExit(0)
                if mode.startswith('exit-'):
                    raise SystemExit(int(mode.split('-')[1]))
            if mode == 'crash-after-browser':
                while not (root / 'browser.ready').exists():
                    time.sleep(0.005)
                raise SystemExit(5)
            while True:
                time.sleep(0.05)
        '''))
        self.gdbus = self.root / "gdbus"
        self.gdbus.write_text(f"#!{sys.executable}\n" + textwrap.dedent(r'''
            from pathlib import Path
            import sys
            root = Path(__file__).parent
            if '--session' not in sys.argv:
                raise SystemExit(10)
            if sys.argv[-1] == 'org.freedesktop.impl.portal.desktop.kiosk':
                print('(true,)' if (root / 'backend.ready').exists() else '(false,)')
            elif sys.argv[-2:] == ['org.freedesktop.portal.FileChooser', 'version']:
                if not (root / 'frontend.ready').exists():
                    raise SystemExit(1)
                version = (root / 'version').read_text() if (root / 'version').exists() else '3'
                print('(<uint32 ' + version + '>,)')
            else:
                raise SystemExit(11)
        '''))
        self.gdbus.chmod(0o700)
        self.session = None
        self.addCleanup(self.cleanup_children)

    def command(self, kind, mode):
        return [sys.executable, str(self.child), kind, str(self.root), mode]

    def make_session(self, *, backend="hold", frontend="hold", browser="exit-0"):
        self.session = MODULE.Session(
            self.command("backend", backend), self.command("frontend", frontend),
            str(self.gdbus), self.command("browser", browser),
            ready_timeout=0.6, stop_timeout=0.1, poll_interval=0.01,
        )
        return self.session

    def cleanup_children(self):
        if self.session is not None:
            for _, process in self.session.children:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait(timeout=2)

    def assert_children_reaped(self):
        for _, process in self.session.children:
            self.assertIsNotNone(process.poll())
            self.assertFalse(Path(f"/proc/{process.pid}").exists())

    def test_browser_waits_for_both_ready_and_all_helpers_exit_with_it(self):
        session = self.make_session()
        self.assertEqual(session.run(), 0)
        self.assertEqual(json.loads((self.root / "browser-start.json").read_text()), {
            "backend_ready": True, "frontend_ready": True,
        })
        self.assert_children_reaped()

    def test_old_portal_version_never_starts_browser(self):
        (self.root / "version").write_text("2")
        session = self.make_session()
        with self.assertRaisesRegex(MODULE.SessionError, "portal was not ready"):
            session.run()
        self.assertFalse((self.root / "browser.pid").exists())
        self.assert_children_reaped()

    def test_unready_backend_prevents_frontend_and_browser(self):
        session = self.make_session(backend="not-ready")
        with self.assertRaisesRegex(MODULE.SessionError, "USB picker was not ready"):
            session.run()
        self.assertFalse((self.root / "frontend.pid").exists())
        self.assertFalse((self.root / "browser.pid").exists())
        self.assert_children_reaped()

    def test_failed_backend_never_opens_browser(self):
        session = self.make_session(backend="fail")
        with self.assertRaisesRegex(MODULE.SessionError, "USB picker exited"):
            session.run()
        self.assertFalse((self.root / "browser.pid").exists())
        self.assert_children_reaped()

    def test_frontend_failure_closes_an_existing_browser(self):
        session = self.make_session(frontend="crash-after-browser", browser="hold")
        with self.assertRaisesRegex(MODULE.SessionError, "portal exited"):
            session.run()
        self.assertTrue((self.root / "browser.pid").exists())
        self.assert_children_reaped()

    def test_hung_helpers_are_killed_and_browser_status_is_preserved(self):
        session = self.make_session(backend="ignore-term", frontend="ignore-term", browser="exit-7")
        self.assertEqual(session.run(), 7)
        self.assert_children_reaped()

    def test_browser_descendants_do_not_keep_session_pipe_open(self):
        session = self.make_session(browser="descendant")
        self.assertEqual(session.run(), 0)
        child_pid = int((self.root / "grandchild.pid").read_text())
        state_file = Path(f"/proc/{child_pid}/stat")
        # A reparented zombie is dead and owns no file descriptors; the host's
        # PID1, not this supervisor, is responsible for reaping that process.
        deadline = time.monotonic() + 1
        while state_file.exists():
            try:
                state = state_file.read_text().split(") ", 1)[1][0]
            except FileNotFoundError:
                break
            if state == "Z":
                break
            self.assertLess(time.monotonic(), deadline, "Browser descendant is still running")
            time.sleep(0.01)
        self.assert_children_reaped()

    def test_stop_during_startup_does_not_open_browser(self):
        session = self.make_session(backend="not-ready")
        timer = threading.Timer(0.05, session.stop)
        timer.start()
        try:
            with self.assertRaisesRegex(MODULE.SessionError, "Session stopped"):
                session.run()
        finally:
            timer.join(timeout=1)
        self.assertFalse((self.root / "browser.pid").exists())
        self.assert_children_reaped()

    def test_portal_property_output_must_be_a_supported_uint32(self):
        session = self.make_session()
        for value, expected in (("(<uint32 3>,)", True),
                                ("(<uint32 4>,)", True),
                                ("(<uint32 2>,)", False),
                                ("(true,)", False), ("", False)):
            with self.subTest(value=value):
                session.call = lambda *args: value
                self.assertEqual(session.frontend_ready(), expected)


if __name__ == "__main__":
    unittest.main()
