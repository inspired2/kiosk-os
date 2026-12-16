#!/usr/bin/env python3
"""Keep the USB portal and browser inside one disposable Cage session.

The Nix wrapper starts this on a private D-Bus bus with service activation
disabled. Every helper is an explicit child. A failed helper ends the browser
session; it never enables a general-purpose file chooser.
"""

from __future__ import annotations

import argparse
import os
import re
import signal
import subprocess
import sys
import time


BACKEND_NAME = "org.freedesktop.impl.portal.desktop.kiosk"
FRONTEND_NAME = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"


class SessionError(Exception):
    pass


class Session:
    def __init__(self, backend, frontend, gdbus, browser, *,
                 ready_timeout=15.0, stop_timeout=2.0, poll_interval=0.1):
        self.backend = backend
        self.frontend = frontend
        self.gdbus = gdbus
        self.browser = browser
        self.ready_timeout = ready_timeout
        self.stop_timeout = stop_timeout
        self.poll_interval = poll_interval
        self.children = []
        self.stopping = False

    def stop(self, _signum=None, _frame=None):
        self.stopping = True

    def start(self, name, command):
        if self.stopping:
            raise SessionError("Session stopped during startup")
        process = subprocess.Popen(command, start_new_session=True)
        self.children.append((name, process))
        return process

    def check_helpers(self):
        if self.stopping:
            raise SessionError("Session stopped")
        for name, process in self.children:
            if name != "browser" and process.poll() is not None:
                raise SessionError(f"{name} exited; closing the browser session")

    def call(self, destination, path, method, *arguments):
        try:
            result = subprocess.run(
                [self.gdbus, "call", "--session", "--dest", destination,
                 "--object-path", path, "--method", method, *arguments],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, timeout=1.0, check=False,
            )
        except subprocess.TimeoutExpired:
            return ""
        return result.stdout.strip() if result.returncode == 0 else ""

    def backend_ready(self):
        return self.call(
            "org.freedesktop.DBus", "/org/freedesktop/DBus",
            "org.freedesktop.DBus.NameHasOwner", BACKEND_NAME,
        ) == "(true,)"

    def frontend_ready(self):
        result = self.call(
            FRONTEND_NAME, PORTAL_PATH, "org.freedesktop.DBus.Properties.Get",
            "org.freedesktop.portal.FileChooser", "version",
        )
        match = re.fullmatch(r"\(<uint32 ([0-9]+)>,\)", result)
        return match is not None and int(match[1]) >= 3

    def wait_ready(self, name, probe):
        deadline = time.monotonic() + self.ready_timeout
        while True:
            self.check_helpers()
            if probe():
                self.check_helpers()
                return
            if time.monotonic() >= deadline:
                raise SessionError(f"{name} was not ready before the timeout")
            time.sleep(self.poll_interval)

    @staticmethod
    def signal_group(process, signum):
        # All children have their own process group. Include descendants even
        # when the group leader has exited, so they cannot keep Cage's pipe open.
        try:
            os.killpg(process.pid, signum)
        except ProcessLookupError:
            pass

    def cleanup(self):
        for _, process in reversed(self.children):
            self.signal_group(process, signal.SIGTERM)
        deadline = time.monotonic() + self.stop_timeout
        for _, process in reversed(self.children):
            try:
                process.wait(timeout=max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                pass
        # Kill remaining descendants as well as a non-responsive group leader.
        for name, process in reversed(self.children):
            self.signal_group(process, signal.SIGKILL)
            try:
                process.wait(timeout=self.stop_timeout)
            except subprocess.TimeoutExpired:
                # A kernel I/O wait on faulty media can defer even SIGKILL.
                # Do not keep the supervisor alive indefinitely; systemd owns
                # the enclosing Cage control group and final service cleanup.
                print(f"[kiosk-picker] {name} has not exited after SIGKILL", file=sys.stderr)

    def run(self):
        try:
            self.start("USB picker", self.backend)
            self.wait_ready("USB picker", self.backend_ready)
            self.start("FileChooser portal", self.frontend)
            self.wait_ready("FileChooser portal", self.frontend_ready)
            browser = self.start("browser", self.browser)
            while browser.poll() is None:
                self.check_helpers()
                time.sleep(self.poll_interval)
            return browser.returncode if browser.returncode >= 0 else 128 - browser.returncode
        finally:
            self.cleanup()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", required=True)
    parser.add_argument("--frontend", required=True)
    parser.add_argument("--gdbus", required=True)
    parser.add_argument("browser", nargs=argparse.REMAINDER)
    arguments = parser.parse_args(argv)
    browser = arguments.browser
    if browser[:1] == ["--"]:
        browser = browser[1:]
    if not browser:
        parser.error("a browser command is required")
    if not os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        parser.error("a private session bus is required")
    session = Session([arguments.backend], [arguments.frontend], arguments.gdbus, browser)
    signal.signal(signal.SIGTERM, session.stop)
    signal.signal(signal.SIGINT, session.stop)
    try:
        return session.run()
    except (SessionError, OSError) as error:
        print(f"[kiosk-picker] {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
