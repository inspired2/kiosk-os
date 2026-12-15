#!/usr/bin/env python3
"""Install one validated daily reboot timer; never run config-supplied commands."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from zoneinfo import ZoneInfo

from kiosk_session import clock_minutes, load_effective, text_value


TIMER = "kiosk-scheduled-reboot.timer"


def timer_text(config: dict) -> str | None:
    at = text_value(config, "reboot_at", "")
    if not at:
        return None
    clock_minutes(at)
    timezone = text_value(config, "timezone", "Europe/Berlin")
    if not re.fullmatch(r"[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)*", timezone):
        raise ValueError("invalid reboot timezone")
    ZoneInfo(timezone)
    return (
        "[Unit]\nDescription=Daily kiosk maintenance reboot\n"
        "After=time-set.target time-sync.target\n\n"
        "[Timer]\n"
        f"OnCalendar=*-*-* {at}:00 {timezone}\n"
        "AccuracySec=1s\nRandomizedDelaySec=0\nPersistent=false\n"
        "Unit=kiosk-scheduled-reboot.service\n"
    )


def apply_schedule(config: dict, unit_dir: Path, systemctl: str, *, run=subprocess.run):
    content = timer_text(config)
    target = unit_dir / TIMER
    if target.exists() or target.is_symlink():
        run([systemctl, "stop", TIMER], check=True)
    if content is None:
        if target.exists() or target.is_symlink():
            target.unlink()
            run([systemctl, "daemon-reload"], check=True)
        return
    unit_dir.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=unit_dir,
                                         prefix=".kiosk-reboot-", delete=False) as out:
            temporary = Path(out.name)
            out.write(content)
            out.flush()
            os.fsync(out.fileno())
        temporary.chmod(0o644)
        temporary.replace(target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    run([systemctl, "daemon-reload"], check=True)
    run([systemctl, "start", TIMER], check=True)


def maintenance_reboot(systemctl: str, override: Path, installing: Path, *, run=subprocess.run) -> bool:
    if override.exists() or installing.exists():
        print("[kiosk-power] Scheduled reboot skipped while the installer is active", flush=True)
        return False
    run([systemctl, "reboot"], check=True)
    return True


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("apply", "reboot"))
    parser.add_argument("--config", default="/run/kiosk/effective.json")
    parser.add_argument("--unit-dir", default="/run/systemd/system")
    parser.add_argument("--systemctl", required=True)
    parser.add_argument("--override", default="/tmp/kiosk-homepage-override")
    parser.add_argument("--installing", default="/run/kiosk/installing")
    args = parser.parse_args()
    if args.action == "apply":
        apply_schedule(load_effective(args.config), Path(args.unit_dir), args.systemctl)
    else:
        maintenance_reboot(args.systemctl, Path(args.override), Path(args.installing))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print(f"[kiosk-power] {error}", file=sys.stderr)
        raise SystemExit(1)
