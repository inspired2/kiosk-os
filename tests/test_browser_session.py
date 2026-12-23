"""Exercise the real launcher body with subprocess substitutes for GUI programs.

These tests verify profile isolation and cleanup, not real Chromium or Wayland.
Nix evaluation is separately required to check the generated service and policy.
"""

import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG_TEXT = "homepage=https://astrafoto.ru\nbrowser_mode=fullscreen\n"


class BrowserSession(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="kiosk-session-test-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.runtime = self.base / "runtime"
        self.runtime.mkdir(mode=0o700)
        self.home = self.base / "persistent-home"
        self.home.mkdir()
        for directory in (".config", ".cache", ".local/share"):
            path = self.home / directory
            path.mkdir(parents=True)
            (path / "prior-customer-state").write_text("must not be reused")
        self.old_profile = self.home / ".config/chromium/Default"
        self.old_profile.mkdir(parents=True)
        (self.old_profile / "selected-photos").write_text("old selection")
        self.usb = self.base / "customer-usb"
        self.usb.mkdir()
        (self.usb / "photo.jpg").write_bytes(b"customer's original file")
        (self.home / "USB").symlink_to(self.usb, target_is_directory=True)
        self.wayland_runtime = self.base / "wayland-runtime"
        self.wayland_runtime.mkdir()
        self.config = self.base / "kiosk.conf"
        self.homepage_override = self.base / "kiosk-homepage-override"
        self.wallpaper_pid = self.base / "wallpaper.pid"
        self.curl_report = self.base / "curl.json"
        self.default_wallpaper = self.base / "default.jpg"
        self.run_number = 0

        self.browser = self.make_executable("browser", r'''
import json
import os
from pathlib import Path
import signal
import stat
import sys
import time

def argument(name):
    return next(value.split("=", 1)[1] for value in sys.argv[1:]
                if value.startswith(name + "="))

pid_file = Path(os.environ["TEST_WALLPAPER_PID"])
if os.environ["TEST_EXPECT_WALLPAPER"] == "1":
    deadline = time.monotonic() + 3
    while not pid_file.exists():
        if time.monotonic() > deadline:
            raise SystemExit(90)
        time.sleep(0.01)

profile = Path(argument("--user-data-dir"))
cache = Path(argument("--disk-cache-dir"))
xdg = {key: Path(os.environ[key]) for key in
       ("XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME")}
report = {
    "profile": str(profile),
    "cache": str(cache),
    "session": str(profile.parent),
    "previous_selection": (profile / "selected-photos").exists(),
    "previous_xdg_state": any((path / "prior-customer-state").exists()
                              for path in xdg.values()),
    "session_mode": stat.S_IMODE(profile.parent.stat().st_mode),
    "home": os.environ["HOME"],
    "wayland_runtime": os.environ["XDG_RUNTIME_DIR"],
    "usb_readable": (Path(os.environ["HOME"]) / "USB/photo.jpg").read_bytes()
                    == b"customer's original file",
    "arguments": sys.argv[1:],
    "xdg": {key: str(path) for key, path in xdg.items()},
    "locale": {key: os.environ.get(key) for key in
               ("LANG", "LC_ALL", "LC_MESSAGES", "LANGUAGE")},
    "keyboard": {key: os.environ.get(key) for key in
                 ("XKB_DEFAULT_LAYOUT", "XKB_DEFAULT_OPTIONS")},
    "wallpaper_download_present": (profile.parent / "wallpaper.jpg").exists(),
}
profile.mkdir(parents=True, exist_ok=True)
cache.mkdir(parents=True, exist_ok=True)
(profile / "selected-photos").write_text("this customer's selection")
(cache / "cached-photo").write_text("this customer's cached data")
for path in xdg.values():
    (path / "prior-customer-state").write_text("this customer's state")
Path(os.environ["TEST_REPORT"]).write_text(json.dumps(report))
if os.environ.get("TEST_BROWSER_SIGNAL") == "9":
    os.kill(os.getpid(), signal.SIGKILL)
raise SystemExit(int(os.environ.get("TEST_BROWSER_EXIT", "0")))
''')
        self.wallpaper = self.make_executable("wallpaper", r'''
import os
from pathlib import Path
import signal
import time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
Path(os.environ["TEST_WALLPAPER_PID"]).write_text(str(os.getpid()))
while True:
    time.sleep(0.1)
''')
        self.curl = self.make_executable("curl", r'''
import json
import os
from pathlib import Path
import sys
Path(os.environ["TEST_CURL_REPORT"]).write_text(json.dumps(sys.argv[1:]))
status = int(os.environ.get("TEST_CURL_EXIT", "0"))
Path(sys.argv[sys.argv.index("-o") + 1]).write_bytes(
    b"partial wallpaper" if status else b"test wallpaper")
raise SystemExit(status)
''')

        source = (ROOT / "modules/kiosk.nix").read_text()
        start = 'kioskStartScript = pkgs.writeShellScript "kiosk-start" \'\''
        body = source.split(start, 1)[1].split("\n  '';", 1)[0]
        body = textwrap.dedent(body).replace("''${", "${")
        replacements = {
            'CONFIG_FILE="/etc/kiosk/config"': f'CONFIG_FILE="{self.config}"',
            "/tmp/kiosk-homepage-override": str(self.homepage_override),
            "/etc/kiosk/wallpaper-default.jpg": str(self.default_wallpaper),
            # The runner has its own lifecycle tests. Here the fake browser
            # observes the launcher arguments and disposable profile directly.
            "${usbPicker.session}/bin/kiosk-picker-session": str(self.browser),
            "${pkgs.swaybg}/bin/swaybg": str(self.wallpaper),
            "${pkgs.curl}/bin/curl": str(self.curl),
        }
        for name in ("mktemp", "mkdir", "rm"):
            executable = shutil.which(name)
            if executable is None:
                self.skipTest(f"{name} is unavailable")
            replacements[f"${{pkgs.coreutils}}/bin/{name}"] = executable
        for original, substitute in replacements.items():
            body = body.replace(original, substitute)
        self.launcher = self.base / "launcher.sh"
        self.launcher.write_text(body)

    def make_executable(self, name, body):
        path = self.base / name
        path.write_text(f"#!{sys.executable}\n" + textwrap.dedent(body))
        path.chmod(0o700)
        return path

    def run_launcher(self, wallpaper="none", exit_code=0, crash=False,
                     runtime=True, config_text=DEFAULT_CONFIG_TEXT,
                     homepage_override=None, inherited_env=None, curl_exit=0):
        self.run_number += 1
        report_path = self.base / f"report-{self.run_number}.json"
        if config_text is None:
            self.config.unlink(missing_ok=True)
        else:
            self.config.write_text(
                config_text
                + ("wallpaper=https://image.example/wallpaper.jpg\n"
                   if wallpaper == "remote" else "")
            )
        if homepage_override is None:
            self.homepage_override.unlink(missing_ok=True)
        else:
            self.homepage_override.write_text(homepage_override + "\n")
        if wallpaper == "local":
            self.default_wallpaper.write_bytes(b"test wallpaper")
        else:
            self.default_wallpaper.unlink(missing_ok=True)
        self.wallpaper_pid.unlink(missing_ok=True)
        self.curl_report.unlink(missing_ok=True)
        env = os.environ | {
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.home / ".config"),
            "XDG_CACHE_HOME": str(self.home / ".cache"),
            "XDG_DATA_HOME": str(self.home / ".local/share"),
            "XDG_RUNTIME_DIR": str(self.wayland_runtime),
            "TEST_REPORT": str(report_path),
            "TEST_WALLPAPER_PID": str(self.wallpaper_pid),
            "TEST_EXPECT_WALLPAPER": str(int(
                wallpaper == "local" or (wallpaper == "remote" and curl_exit == 0))),
            "TEST_CURL_REPORT": str(self.curl_report),
            "TEST_CURL_EXIT": str(curl_exit),
            "TEST_BROWSER_EXIT": str(exit_code),
            "TEST_BROWSER_SIGNAL": "9" if crash else "",
        }
        if inherited_env is not None:
            env.update(inherited_env)
        if runtime is True:
            env["RUNTIME_DIRECTORY"] = str(self.runtime)
        elif runtime is False:
            env.pop("RUNTIME_DIRECTORY", None)
        else:
            env["RUNTIME_DIRECTORY"] = str(runtime)
        try:
            completed = subprocess.run(
                ["bash", str(self.launcher)], env=env,
                capture_output=True, text=True, timeout=5,
            )
            wallpaper_gone = True
            if self.wallpaper_pid.exists():
                pid = int(self.wallpaper_pid.read_text())
                wallpaper_gone = not Path(f"/proc/{pid}").exists()
            report = json.loads(report_path.read_text()) if report_path.exists() else None
            return completed, report, wallpaper_gone
        finally:
            if self.wallpaper_pid.exists():
                try:
                    os.kill(int(self.wallpaper_pid.read_text()), signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def assert_private_fresh_session(self, report,
                                     homepage="https://astrafoto.ru",
                                     browser_mode="fullscreen",
                                     locale="en_US.UTF-8"):
        self.assertFalse(report["previous_selection"])
        self.assertFalse(report["previous_xdg_state"])
        self.assertEqual(report["session_mode"], 0o700)
        session = Path(report["session"])
        self.assertEqual(session.parent, self.runtime)
        self.assertEqual(Path(report["profile"]).parent, session)
        self.assertTrue(Path(report["cache"]).is_relative_to(session))
        for path in report["xdg"].values():
            self.assertTrue(Path(path).is_relative_to(session))
        self.assertEqual(report["home"], str(self.home))
        self.assertEqual(report["wayland_runtime"], str(self.wayland_runtime))
        self.assertTrue(report["usb_readable"])
        self.assertIn("--incognito", report["arguments"])
        mode_flag = "--start-fullscreen" if browser_mode == "fullscreen" else "--kiosk"
        self.assertIn(mode_flag, report["arguments"])
        self.assertEqual(report["arguments"][-1], homepage)
        self.assertEqual(
            [arg for arg in report["arguments"] if arg.startswith("--homepage=")],
            [f"--homepage={homepage}"],
        )
        self.assertEqual(
            [arg for arg in report["arguments"] if not arg.startswith("--")],
            [homepage],
        )
        self.assertEqual(report["locale"], {
            "LANG": locale,
            "LC_ALL": locale,
            "LC_MESSAGES": locale,
            "LANGUAGE": locale.split("_", 1)[0],
        })

    def test_ssh_key_comments_do_not_stop_the_browser(self):
        # SSH validates these values separately. Even an invalid key must not
        # feed its free-form comment into the browser's shell-value parser.
        settings = (DEFAULT_CONFIG_TEXT
                    + "admin_ssh_key=ssh-ed25519 key-one Alice's laptop\n"
                    + 'admin_ssh_key=ssh-ed25519 key-two Bob"s laptop\n')
        completed, report, _ = self.run_launcher(config_text=settings)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assert_private_fresh_session(report)

    def test_ssh_key_comments_do_not_stop_idle_configuration_loading(self):
        self.config.write_text("session_idle=0\ndpms_idle=0\n"
                               "admin_ssh_key=ssh-ed25519 key-one Alice's laptop\n"
                               'admin_ssh_key=ssh-ed25519 key-two Bob"s laptop\n')
        source = (ROOT / "modules/power.nix").read_text()
        start = 'idleWatcherScript = pkgs.writeShellScript "kiosk-idle-watcher" \'\''
        body = source.split(start, 1)[1].split("\n  '';", 1)[0]
        body = textwrap.dedent(body).replace("''${", "${")
        body = body.replace('CONFIG_FILE="/etc/kiosk/config"',
                            f'CONFIG_FILE="{self.config}"')
        body = body.replace("${pkgs.sway}/bin/swaymsg", "/unused-swaymsg")
        body = body.replace("${pkgs.swayidle}/bin/swayidle", "/unused-swayidle")
        # Substitute only the terminal sleep; exercise the real parser. This
        # does not claim that the existing idle/Cage integration works.
        body = body.replace("exec sleep infinity", "printf 'idle-ready\\n'")
        completed = subprocess.run(["bash", "-c", body], capture_output=True,
                                   text=True, timeout=5)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout, "idle-ready\n")

    def test_locale_from_effective_config_overrides_inherited_language(self):
        inherited_env = {
            "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
            "LC_MESSAGES": "de_DE.UTF-8", "LANGUAGE": "de:fr",
            "XKB_DEFAULT_LAYOUT": "ru,us",
            "XKB_DEFAULT_OPTIONS": "grp:win_space_toggle",
        }
        # The launcher consumes the same file after local or remote config loading.
        for value, locale in (("ru_RU.UTF-8", "ru_RU.UTF-8"),
                              ("en_US.UTF-8", "en_US.UTF-8"),
                              (" ru_RU.UTF-8 \r", "ru_RU.UTF-8")):
            with self.subTest(locale=value):
                completed, report, _ = self.run_launcher(
                    config_text=DEFAULT_CONFIG_TEXT + f"locale={value}\n",
                    inherited_env=inherited_env)
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assert_private_fresh_session(report, locale=locale)
                self.assertFalse(Path(report["session"]).exists())
                self.assertEqual(report["keyboard"], {
                    "XKB_DEFAULT_LAYOUT": "ru,us",
                    "XKB_DEFAULT_OPTIONS": "grp:win_space_toggle",
                })

    def test_missing_and_invalid_locale_keep_browser_available_in_english(self):
        marker = self.base / "locale-was-executed"
        values = (None, "", "fr_FR.UTF-8", "ru_RU.UTF-8'", f"$(touch {marker})")
        for value in values:
            with self.subTest(locale=value):
                setting = "" if value is None else f"locale={value}\n"
                completed, report, _ = self.run_launcher(
                    config_text=DEFAULT_CONFIG_TEXT + setting,
                    inherited_env={"LANGUAGE": "ru", "LC_MESSAGES": "ru_RU.UTF-8"})
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assert_private_fresh_session(report)
                self.assertFalse(Path(report["session"]).exists())
                if value is None:
                    self.assertNotIn("Unsupported locale", completed.stderr)
                else:
                    self.assertIn("Unsupported locale; using en_US.UTF-8", completed.stderr)
                self.assertFalse(marker.exists())

    def test_home_and_startup_share_local_and_remote_config_url(self):
        # Both local and successfully fetched remote settings reach the launcher
        # through the same effective config file. No network request is mocked here.
        urls = (
            "https://astrafoto.ru/?mode=print&next=order%3Fa%3Db#photos",
            "https://remote.example/photo?album=summer&size=10x15",
        )
        sessions = []
        for source, url in zip(("local", "remote"), urls):
            with self.subTest(source=source):
                completed, report, _ = self.run_launcher(
                    config_text=f"homepage={url}\nbrowser_mode=fullscreen\n")
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assert_private_fresh_session(report, homepage=url)
                self.assertFalse(Path(report["session"]).exists())
                sessions.append(report["session"])
        self.assertNotEqual(*sessions)

    def test_home_and_startup_share_defaults_and_installer_override(self):
        scenarios = (
            (None, None, "https://example.com"),
            ((ROOT / "configs/default.conf").read_text(), None,
             "https://github.com/LennartKleymann/kiosk-os"),
            ("homepage=https://astrafoto.ru\n", "http://127.0.0.1:8000/?step=1&mode=install",
             "http://127.0.0.1:8000/?step=1&mode=install"),
        )
        for config_text, override, expected_url in scenarios:
            with self.subTest(homepage=expected_url):
                completed, report, _ = self.run_launcher(
                    config_text=config_text, homepage_override=override)
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assert_private_fresh_session(
                    report, homepage=expected_url, browser_mode="kiosk")
                self.assertFalse(Path(report["session"]).exists())

    def test_two_launches_use_distinct_clean_profiles(self):
        stale = self.runtime / "unrelated-old-session"
        stale.mkdir()
        (stale / "selected-photos").write_text("stale data")
        sessions = []
        for _ in range(2):
            completed, report, _ = self.run_launcher()
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assert_private_fresh_session(report)
            self.assertFalse(Path(report["session"]).exists())
            sessions.append(report["session"])
        self.assertNotEqual(*sessions)
        self.assertEqual((stale / "selected-photos").read_text(), "stale data")
        self.assertEqual((self.old_profile / "selected-photos").read_text(), "old selection")
        self.assertEqual((self.usb / "photo.jpg").read_bytes(), b"customer's original file")

    def test_normal_and_error_exits_clean_profile_and_wallpaper(self):
        for wallpaper in ("none", "local", "remote"):
            for exit_code in (0, 37):
                with self.subTest(wallpaper=wallpaper, exit_code=exit_code):
                    completed, report, wallpaper_gone = self.run_launcher(
                        wallpaper=wallpaper, exit_code=exit_code)
                    self.assertEqual(completed.returncode, exit_code, completed.stderr)
                    self.assertIn("[kiosk] Launcher started", completed.stdout)
                    self.assertIn(f"[kiosk] Launcher exited with status {exit_code}",
                                  completed.stderr)
                    self.assert_private_fresh_session(report)
                    self.assertFalse(Path(report["session"]).exists())
                    self.assertTrue(wallpaper_gone)

    def test_remote_wallpaper_has_bounded_download_and_private_storage(self):
        completed, report, wallpaper_gone = self.run_launcher(wallpaper="remote")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assert_private_fresh_session(report)
        arguments = json.loads(self.curl_report.read_text())
        self.assertEqual(arguments[arguments.index("--connect-timeout") + 1], "10")
        self.assertEqual(arguments[arguments.index("--max-time") + 1], "30")
        self.assertIn("-sfL", arguments)
        download = Path(arguments[arguments.index("-o") + 1])
        self.assertEqual(download.parent, Path(report["session"]))
        self.assertTrue(report["wallpaper_download_present"])
        self.assertFalse(download.exists(), "session cleanup must remove wallpaper data")
        self.assertTrue(wallpaper_gone)

    def test_failed_wallpaper_transfer_does_not_display_partial_file_or_block_browser(self):
        # curl uses 22 for an HTTP error with --fail and 28 for a timeout.
        for curl_exit in (22, 28):
            with self.subTest(curl_exit=curl_exit):
                completed, report, wallpaper_gone = self.run_launcher(
                    wallpaper="remote", curl_exit=curl_exit)
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assert_private_fresh_session(report)
                arguments = json.loads(self.curl_report.read_text())
                self.assertEqual(arguments[arguments.index("--connect-timeout") + 1], "10")
                self.assertEqual(arguments[arguments.index("--max-time") + 1], "30")
                self.assertFalse(report["wallpaper_download_present"],
                                 "partial data must be removed before the browser starts")
                self.assertFalse(self.wallpaper_pid.exists(),
                                 "swaybg must not start for a failed transfer")
                self.assertTrue(wallpaper_gone)
                self.assertIn("Wallpaper download failed; continuing without wallpaper",
                              completed.stderr)
                self.assertIn("[kiosk] Starting USB picker and browser", completed.stdout)
                self.assertNotIn("https://image.example", completed.stdout + completed.stderr)

    def test_killed_browser_cleans_profile_and_wallpaper(self):
        completed, report, wallpaper_gone = self.run_launcher(
            wallpaper="local", crash=True)
        self.assertEqual(completed.returncode, 128 + signal.SIGKILL, completed.stderr)
        self.assert_private_fresh_session(report)
        self.assertFalse(Path(report["session"]).exists())
        self.assertTrue(wallpaper_gone)

    def test_unavailable_runtime_never_falls_back_to_persistent_profile(self):
        regular_file = self.base / "not-a-directory"
        regular_file.write_text("unavailable runtime")
        for runtime in (False, regular_file):
            with self.subTest(runtime=runtime):
                completed, report, _ = self.run_launcher(runtime=runtime)
                self.assertNotEqual(completed.returncode, 0)
                self.assertIsNone(report, "browser must not start without its private runtime")
                self.assertEqual((self.old_profile / "selected-photos").read_text(),
                                 "old selection")


if __name__ == "__main__":
    unittest.main()
