#!/usr/bin/env python3
"""Trusted native controls and browser supervision inside the kiosk compositor.

No HTTP endpoint, browser extension, desktop launcher or arbitrary-command
interface is exposed. Swayidle reports compositor input inactivity with signals.
It cannot tell whether a website is still uploading or processing an order.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import locale
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import time

from kiosk_session import (BrowserProcess, IdleState, SessionOptions, display_is_open,
                           installer_options, load_effective)


WORDS = {
    "ru": {
        "finish": "Завершить сеанс",
        "continue": "Продолжить",
        "confirm_title": "Завершить сеанс?",
        "confirm_body": "Данные этого сеанса браузера будут удалены.\nФайлы на флешке сохранятся.",
        "warning_title": "Вы ещё здесь?",
        "warning_body": "Нет действий с клавиатурой, мышью или экраном.\nЕсли загружаете фотографии или оформляете заказ,\nнажмите «Продолжить».",
        "countdown": "Сеанс завершится через {seconds} с.",
    },
    "en": {
        "finish": "Finish session",
        "continue": "Continue",
        "confirm_title": "Finish this session?",
        "confirm_body": "This browser session's data will be cleared.\nFiles on your USB drive will be kept.",
        "warning_title": "Are you still here?",
        "warning_body": "No keyboard, mouse or touch activity was detected.\nIf you are uploading photos or completing an order,\npress Continue.",
        "countdown": "This session will end in {seconds} s.",
    },
}


class SessionUI:
    def __init__(self, args, options: SessionOptions):
        self.args = args
        self.configured_options = options
        self.installer_active = Path(args.override).exists() or Path(args.installing).exists()
        self.options = options = installer_options(options, self.installer_active)
        self.words = WORDS["ru" if options.locale.startswith("ru_") else "en"]
        self.state = IdleState(options)
        self.browser = BrowserProcess(args.browser, Path(args.runtime))
        self.watchers: dict[str, subprocess.Popen] = {}
        self.next_browser_start = time.monotonic()
        self.dialog = None
        self.dialog_kind = None
        self.countdown = None
        self.last_countdown = None
        self.button_window = None
        self.exit_code = 0
        self.last_power = None
        self.power_retry_at = 0.0
        self.last_open = display_is_open(options, datetime.now(timezone.utc))

        self.install_style()
        if options.end_session_button:
            self.make_finish_button()
        self.connect_signals()
        self.start_watcher("session")
        self.start_watcher("display")
        GLib.timeout_add(200, self.tick)
        self.apply_power()

    def install_style(self):
        css = Gtk.CssProvider()
        css.load_from_data(b"""
            window.kiosk-controls { background: transparent; }
            .kiosk-card { background: #f7f8fa; color: #17212b; border: 2px solid #53687c;
                          border-radius: 12px; padding: 22px; }
            .kiosk-title { font-size: 23px; font-weight: bold; margin-bottom: 14px; }
            .kiosk-body { font-size: 17px; margin-bottom: 12px; }
            .kiosk-countdown { font-size: 20px; font-weight: bold; margin: 10px 0; }
            .kiosk-finish, .kiosk-continue { font-size: 16px; padding: 10px 18px;
                                           border-radius: 8px; min-height: 28px; }
            .kiosk-finish { background: #8f2335; color: white; border: 1px solid #701d2b; }
            .kiosk-continue { background: #075c92; color: white; border: 1px solid #084971; }
        """)
        Gtk.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    def layer_window(self, *, keyboard=False):
        window = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
        window.set_decorated(False)
        window.set_resizable(False)
        window.get_style_context().add_class("kiosk-controls")
        screen = window.get_screen()
        visual = screen.get_rgba_visual()
        if visual is not None:
            window.set_visual(visual)
        GtkLayerShell.init_for_window(window)
        GtkLayerShell.set_namespace(window, "kiosk-session-controls")
        GtkLayerShell.set_layer(window, GtkLayerShell.Layer.OVERLAY)
        GtkLayerShell.set_exclusive_zone(window, 0)
        mode = GtkLayerShell.KeyboardMode.EXCLUSIVE if keyboard else GtkLayerShell.KeyboardMode.NONE
        GtkLayerShell.set_keyboard_mode(window, mode)
        return window

    def make_finish_button(self):
        self.button_window = self.layer_window()
        GtkLayerShell.set_anchor(self.button_window, GtkLayerShell.Edge.LEFT, True)
        GtkLayerShell.set_anchor(self.button_window, GtkLayerShell.Edge.BOTTOM, True)
        GtkLayerShell.set_margin(self.button_window, GtkLayerShell.Edge.LEFT, 12)
        GtkLayerShell.set_margin(self.button_window, GtkLayerShell.Edge.BOTTOM, 12)
        button = Gtk.Button(label=self.words["finish"])
        button.get_style_context().add_class("kiosk-finish")
        button.connect("clicked", lambda *_: self.show_dialog("confirm"))
        self.button_window.add(button)
        self.button_window.show_all()

    def close_dialog(self):
        if self.dialog is not None:
            self.dialog.destroy()
        self.dialog = None
        self.dialog_kind = None
        self.countdown = None
        self.last_countdown = None

    def show_dialog(self, kind):
        if self.dialog_kind == kind:
            return
        self.close_dialog()
        window = self.layer_window(keyboard=True)
        self.dialog, self.dialog_kind = window, kind
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        card.get_style_context().add_class("kiosk-card")
        title = Gtk.Label(label=self.words[kind + "_title"])
        title.get_style_context().add_class("kiosk-title")
        body = Gtk.Label(label=self.words[kind + "_body"])
        body.set_justify(Gtk.Justification.CENTER)
        body.get_style_context().add_class("kiosk-body")
        card.pack_start(title, False, False, 0)
        card.pack_start(body, False, False, 0)
        self.countdown = Gtk.Label()
        self.countdown.get_style_context().add_class("kiosk-countdown")
        if kind == "warning":
            card.pack_start(self.countdown, False, False, 0)
        buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        buttons.set_halign(Gtk.Align.CENTER)
        keep = Gtk.Button(label=self.words["continue"])
        keep.get_style_context().add_class("kiosk-continue")
        keep.connect("clicked", lambda *_: self.continue_session())
        finish = Gtk.Button(label=self.words["finish"])
        finish.get_style_context().add_class("kiosk-finish")
        finish.connect("clicked", lambda *_: self.reset_browser())
        buttons.pack_start(keep, False, False, 0)
        buttons.pack_start(finish, False, False, 0)
        card.pack_start(buttons, False, False, 0)
        window.add(card)
        window.connect("delete-event", lambda *_: self.continue_session())
        window.show_all()
        keep.grab_focus()

    def signal_callback(self, function):
        def received(*_):
            GLib.idle_add(self.dispatch, function)
        return received

    def dispatch(self, function):
        try:
            function()
        except Exception as error:
            print(f"[kiosk-session] control failure: {error}", file=sys.stderr, flush=True)
            self.exit_code = 1
            Gtk.main_quit()
        return False

    def connect_signals(self):
        actions = {
            signal.SIGUSR1: self.session_idle,
            signal.SIGUSR2: self.activity,
            signal.SIGRTMIN: self.display_idle,
            signal.SIGRTMIN + 1: self.display_activity,
            signal.SIGTERM: Gtk.main_quit,
            signal.SIGINT: Gtk.main_quit,
        }
        for sig, function in actions.items():
            signal.signal(sig, self.signal_callback(function))

    def stop_watcher(self, kind):
        child = self.watchers.pop(kind, None)
        if child is None:
            return
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=2)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()

    def start_watcher(self, kind):
        self.stop_watcher(kind)
        minutes = self.options.session_idle if kind == "session" else self.options.dpms_idle
        if not minutes:
            return
        idle_signal = signal.SIGUSR1 if kind == "session" else signal.SIGRTMIN
        resume_signal = signal.SIGUSR2 if kind == "session" else signal.SIGRTMIN + 1
        commands = [shlex.join([self.args.kill, "-s", str(int(sig)), str(os.getpid())])
                    for sig in (idle_signal, resume_signal)]
        self.watchers[kind] = subprocess.Popen([
            self.args.swayidle, "-w", "timeout", str(minutes * 60), commands[0],
            "resume", commands[1],
        ])

    def sway(self, *command):
        result = subprocess.run([self.args.swaymsg, "--quiet", *command],
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                text=True, timeout=3)
        if result.returncode:
            raise RuntimeError("compositor command failed")

    def session_idle(self):
        self.state.idle(time.monotonic())
        if self.state.warning_deadline is not None:
            self.show_dialog("warning")
        self.apply_power()

    def activity(self):
        self.state.activity()
        if self.dialog_kind == "warning":
            self.close_dialog()
        self.apply_power()

    def display_idle(self):
        self.state.display_idle = True
        self.apply_power()

    def display_activity(self):
        self.state.display_idle = False
        self.apply_power()

    def continue_session(self):
        self.close_dialog()
        self.state.activity()
        # Also re-arm after a button activation that races swayidle's resume.
        self.start_watcher("session")
        self.start_watcher("display")
        self.apply_power()
        return True

    def reset_browser(self):
        self.close_dialog()
        self.state.browser_reset()
        self.browser.request_reset()
        self.apply_power()

    def apply_power(self):
        on = self.state.screen_on(datetime.now(timezone.utc))
        now = time.monotonic()
        if on == self.last_power or now < self.power_retry_at:
            return
        try:
            self.sway("output", "*", "power", "on" if on else "off")
        except (OSError, RuntimeError, subprocess.TimeoutExpired):
            self.power_retry_at = now + 5
            print("[kiosk-session] display power update failed; retrying", file=sys.stderr, flush=True)
        else:
            self.last_power = on
            self.power_retry_at = 0

    def tick(self):
        try:
            return self._tick()
        except Exception as error:
            print(f"[kiosk-session] supervisor failure: {error}", file=sys.stderr, flush=True)
            self.exit_code = 1
            Gtk.main_quit()
            return False

    def _tick(self):
        now = time.monotonic()
        installing = Path(self.args.override).exists() or Path(self.args.installing).exists()
        if installing != self.installer_active:
            self.installer_active = installing
            self.options = installer_options(self.configured_options, installing)
            self.state = IdleState(self.options)
            self.close_dialog()
            self.start_watcher("session")
            self.start_watcher("display")
            self.sway("seat", "*", "hide_cursor", str(self.options.hide_mouse * 1000))
            if self.button_window is not None:
                self.button_window.set_visible(self.options.end_session_button)
            elif self.options.end_session_button:
                self.make_finish_button()
        for kind, child in self.watchers.items():
            if child.poll() is not None:
                raise RuntimeError(f"{kind} idle watcher exited")
        code = self.browser.poll(now)
        if code is not None:
            self.state.browser_reset()
            if self.dialog_kind == "warning":
                self.close_dialog()
            self.next_browser_start = now + 2
        if self.browser.process is None and now >= self.next_browser_start:
            self.sway("input", "type:keyboard", "xkb_switch_layout", "0")
            self.browser.start()
        remaining = self.state.remaining(now)
        if remaining == 0:
            self.reset_browser()
        elif remaining is not None and remaining != self.last_countdown:
            self.show_dialog("warning")
            self.countdown.set_text(self.words["countdown"].format(seconds=remaining))
            self.last_countdown = remaining
        opened = display_is_open(self.options, datetime.now(timezone.utc))
        if opened and not self.last_open:
            # Opening time starts a fresh screen-idle interval even if no one has
            # touched the kiosk since last night. Browser idle state is retained.
            self.state.display_idle = False
            self.start_watcher("display")
        self.last_open = opened
        self.apply_power()
        return True

    def close(self):
        for kind in list(self.watchers):
            self.stop_watcher(kind)
        self.browser.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--runtime", required=True)
    parser.add_argument("--browser", required=True)
    parser.add_argument("--swayidle", required=True)
    parser.add_argument("--swaymsg", required=True)
    parser.add_argument("--kill", required=True)
    parser.add_argument("--override", default="/tmp/kiosk-homepage-override")
    parser.add_argument("--installing", default="/run/kiosk/installing")
    args = parser.parse_args()
    options = SessionOptions.from_config(load_effective(args.config))
    os.environ.update(LANG=options.locale, LC_ALL=options.locale, LC_MESSAGES=options.locale,
                      LANGUAGE=options.locale.split("_", 1)[0])
    locale.setlocale(locale.LC_ALL, "")
    import gi
    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    gi.require_version("GtkLayerShell", "0.1")
    global Gtk, Gdk, GLib, GtkLayerShell
    from gi.repository import Gtk, Gdk, GLib, GtkLayerShell
    Gtk.init([])
    if not GtkLayerShell.is_supported():
        raise RuntimeError("the compositor does not support trusted kiosk controls")
    ui = SessionUI(args, options)
    try:
        Gtk.main()
    finally:
        ui.close()
    return ui.exit_code


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        print(f"[kiosk-session] {error}", file=sys.stderr, flush=True)
        raise SystemExit(1)
