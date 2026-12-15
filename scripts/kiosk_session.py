"""Session primitives shared by the kiosk launcher and trusted native controls.

This module has no GTK dependency so process lifetime, schedules and generated
compositor configuration can be checked without a graphical session.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, replace
from datetime import datetime
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from zoneinfo import ZoneInfo


KEYBOARD_SWITCHES = {
    "win_space": "grp:win_space_toggle",
    "alt_shift": "grp:alt_shift_toggle",
    "ctrl_shift": "grp:ctrl_shift_toggle",
}


def load_effective(path: str | Path) -> dict:
    with Path(path).open(encoding="utf-8") as source:
        value = json.load(source)
    if not isinstance(value, dict):
        raise ValueError("effective configuration must be an object")
    return value


def text_value(config: dict, key: str, default: str) -> str:
    value = config.get(key, default)
    if not isinstance(value, str) or any(ord(char) < 32 for char in value):
        raise ValueError(f"invalid {key} in effective configuration")
    return value


def integer_value(config: dict, key: str, default: int, maximum: int) -> int:
    value = config.get(key, default)
    if type(value) is not int or not 0 <= value <= maximum:
        raise ValueError(f"invalid {key} in effective configuration")
    return value


def clock_minutes(value: str) -> int:
    if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
        raise ValueError("invalid schedule time")
    hour, minute = value.split(":")
    return int(hour) * 60 + int(minute)


@dataclass(frozen=True)
class SessionOptions:
    locale: str = "en_US.UTF-8"
    primary_keyboard_layout: str = "ru"
    secondary_keyboard_layout: str = "us"
    keyboard_switch: str = "win_space"
    session_idle: int = 0
    session_warning: int = 60
    end_session_button: bool = True
    dpms_idle: int = 0
    hide_mouse: int = 0
    display_on: str = ""
    display_off: str = ""
    timezone: str = "Europe/Berlin"

    @classmethod
    def from_config(cls, config: dict) -> "SessionOptions":
        values = {}
        for key in ("locale", "primary_keyboard_layout", "secondary_keyboard_layout",
                    "keyboard_switch", "display_on", "display_off", "timezone"):
            values[key] = text_value(config, key, getattr(cls, key))
        for key in ("session_idle", "dpms_idle"):
            values[key] = integer_value(config, key, getattr(cls, key), 10080)
        values["session_warning"] = integer_value(config, "session_warning", 60, 600)
        if values["session_warning"] < 5:
            raise ValueError("session_warning must provide at least five seconds")
        values["hide_mouse"] = integer_value(config, "hide_mouse", 0, 3600)
        values["end_session_button"] = config.get("end_session_button", True)
        if type(values["end_session_button"]) is not bool:
            raise ValueError("invalid end_session_button in effective configuration")
        for key in ("primary_keyboard_layout", "secondary_keyboard_layout"):
            value = values[key]
            if not value and key == "secondary_keyboard_layout":
                continue
            if not re.fullmatch(r"[a-z][a-z0-9_]{1,15}", value):
                raise ValueError(f"invalid {key} in effective configuration")
        if values["keyboard_switch"] not in KEYBOARD_SWITCHES:
            raise ValueError("invalid keyboard_switch in effective configuration")
        if values["locale"] not in ("ru_RU.UTF-8", "en_US.UTF-8"):
            raise ValueError("invalid locale in effective configuration")
        if bool(values["display_on"]) != bool(values["display_off"]):
            raise ValueError("display_on and display_off must be configured together")
        if values["display_on"]:
            if clock_minutes(values["display_on"]) == clock_minutes(values["display_off"]):
                raise ValueError("display_on and display_off must differ")
        ZoneInfo(values["timezone"])
        return cls(**values)


def installer_options(options: SessionOptions, active: bool) -> SessionOptions:
    if not active:
        return options
    return replace(options, session_idle=0, dpms_idle=0, end_session_button=False,
                   display_on="", display_off="", hide_mouse=0)


def display_is_open(options: SessionOptions, now: datetime) -> bool:
    if not options.display_on:
        return True
    local = now.astimezone(ZoneInfo(options.timezone))
    current = local.hour * 60 + local.minute
    start, end = clock_minutes(options.display_on), clock_minutes(options.display_off)
    if start < end:
        return start <= current < end
    return current >= start or current < end


class IdleState:
    """Input-idle state survives disposable browser restarts within Sway."""

    def __init__(self, options: SessionOptions):
        self.options = options
        self.warning_deadline: float | None = None
        self.display_idle = False
        self.session_idle = False

    def idle(self, now: float) -> None:
        if not self.options.session_idle or self.session_idle:
            return
        self.session_idle = True
        self.warning_deadline = now + self.options.session_warning

    def activity(self) -> None:
        self.session_idle = False
        self.warning_deadline = None
        self.display_idle = False

    def remaining(self, now: float) -> int | None:
        if self.warning_deadline is None:
            return None
        return max(0, math.ceil(self.warning_deadline - now))

    def browser_reset(self) -> None:
        # Do not mark this as human activity or reset the screen-idle clock.
        self.warning_deadline = None

    def screen_on(self, now: datetime) -> bool:
        return display_is_open(self.options, now) and (
            not self.display_idle or self.warning_deadline is not None)


def generate_sway_config(options: SessionOptions, supervisor: str,
                         effective: str, runtime: str) -> str:
    # These are build-generated paths, never commands from kiosk.conf.
    for path in (supervisor, effective, runtime):
        if not re.fullmatch(r"/[A-Za-z0-9_./+-]+", path):
            raise ValueError("unsafe generated supervisor path")
    layouts = options.primary_keyboard_layout
    if options.secondary_keyboard_layout:
        layouts += "," + options.secondary_keyboard_layout
    switch = KEYBOARD_SWITCHES[options.keyboard_switch] if options.secondary_keyboard_layout else ""
    lines = [
        "# Generated kiosk-only compositor configuration. No desktop config is included.",
        "xwayland disable", "default_border none", "default_floating_border none",
        "focus_follows_mouse no", "focus_on_window_activation focus",
        "mouse_warping none", "floating_modifier none", "popup_during_fullscreen smart",
        "workspace_auto_back_and_forth no", "gaps inner 0", "gaps outer 0",
        'output * bg "#000000" solid_color',
        f'input type:keyboard xkb_layout "{layouts}"',
        f'input type:keyboard xkb_options "{switch}"',
        f"seat * hide_cursor {options.hide_mouse * 1000}",
        # Chromium pop-ups and native chooser windows also get the entire output.
        'for_window [shell="xdg_shell"] border none, fullscreen enable',
    ]
    # Preserve Cage -d's VT-switch protection, including inhibited shortcuts.
    for number in range(1, 13):
        lines += [f"bindsym --locked --inhibited Ctrl+Alt+F{number} nop",
                  f"bindsym --locked --inhibited XF86Switch_VT_{number} nop"]
    lines.append(f"exec {supervisor} --config {effective} --runtime {runtime}")
    return "\n".join(lines) + "\n"


class BrowserProcess:
    """Own one process group and one private directory for a browser session.

    The launcher exits after Chromium exits. waitid(WNOWAIT) keeps the leader's
    PID reserved while remaining descendants are killed, before the profile is
    removed and the leader is reaped. This avoids reusing a previous profile
    even when a browser or its wrapper is forcibly killed.
    """

    def __init__(self, launcher: str, runtime: Path, *, env: dict | None = None):
        self.launcher = launcher
        self.runtime = runtime
        self.env = dict(os.environ if env is None else env)
        self.process: subprocess.Popen | None = None
        self.directory: Path | None = None
        self.stop_deadline: float | None = None

    def start(self) -> None:
        if self.process is not None:
            raise RuntimeError("browser session is already running")
        self.directory = Path(tempfile.mkdtemp(prefix="browser.", dir=self.runtime))
        self.directory.chmod(0o700)
        env = self.env | {"RUNTIME_DIRECTORY": str(self.directory)}
        try:
            self.process = subprocess.Popen([self.launcher], env=env, start_new_session=True)
        except BaseException:
            shutil.rmtree(self.directory)
            self.directory = None
            raise

    def _signal(self, sig: int) -> None:
        if self.process is not None:
            try:
                os.killpg(self.process.pid, sig)
            except ProcessLookupError:
                pass

    def request_reset(self, now: float | None = None) -> None:
        if self.process is not None and self.stop_deadline is None:
            self.stop_deadline = (time.monotonic() if now is None else now) + 3
            self._signal(signal.SIGTERM)

    def poll(self, now: float | None = None) -> int | None:
        if self.process is None:
            return None
        current = time.monotonic() if now is None else now
        if self.stop_deadline is not None and current >= self.stop_deadline:
            self._signal(signal.SIGKILL)
        result = os.waitid(os.P_PID, self.process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
        if result is None:
            return None
        # The unreaped leader's PID still identifies only our own process group.
        self._signal(signal.SIGKILL)
        code = self.process.wait()
        self.process = None
        self.stop_deadline = None
        if self.directory is not None:
            shutil.rmtree(self.directory)
            self.directory = None
        return code

    def close(self) -> None:
        if self.process is None:
            return
        self.request_reset()
        deadline = time.monotonic() + 4
        while self.process is not None and time.monotonic() < deadline:
            self.poll()
            if self.process is not None:
                time.sleep(0.02)
        if self.process is not None:
            self._signal(signal.SIGKILL)
            # waitid without WNOHANG waits without reaping the reserved leader.
            os.waitid(os.P_PID, self.process.pid, os.WEXITED | os.WNOWAIT)
            self.poll()


def browser_values(config: dict) -> list[str]:
    values = [text_value(config, key, default) for key, default in (
        ("homepage", "https://example.com"), ("browser_mode", "kiosk"),
        ("locale", "en_US.UTF-8"), ("wallpaper", ""))]
    sound = config.get("sound", True)
    if type(sound) is not bool:
        raise ValueError("invalid sound in effective configuration")
    return values + ["yes" if sound else "no"]


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="action", required=True)
    values = sub.add_parser("browser-values")
    values.add_argument("config")
    sway = sub.add_parser("sway-config")
    sway.add_argument("--config", required=True)
    sway.add_argument("--output", required=True)
    sway.add_argument("--supervisor", required=True)
    sway.add_argument("--runtime", required=True)
    args = parser.parse_args()
    if args.action == "browser-values":
        data = browser_values(load_effective(args.config))
        sys.stdout.buffer.write(("\0".join(data) + "\0").encode("utf-8"))
    else:
        options = SessionOptions.from_config(load_effective(args.config))
        options = installer_options(options, Path("/tmp/kiosk-homepage-override").exists()
                                    or Path("/run/kiosk/installing").exists())
        rendered = generate_sway_config(options, args.supervisor, args.config, args.runtime)
        Path(args.output).write_text(rendered, encoding="utf-8")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, KeyError) as error:
        print(f"[kiosk-session] {error}", file=sys.stderr)
        raise SystemExit(1)
