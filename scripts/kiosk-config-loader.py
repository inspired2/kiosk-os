#!/usr/bin/env python3
"""Load, validate and publish kiosk settings once at boot, with safe fallback."""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile

from kiosk_config import (
    ConfigError, DEFAULTS, LOCAL_ONLY, MAX_CONFIG_BYTES, PRIVATE_KEYS,
    as_text, parse, public_values, redacted_values, revalidate, validate,
    xkb_layouts,
)


def atomic_write(path: Path, text: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=".kiosk-", delete=False) as stream:
            temporary = Path(stream.name)
            os.fchmod(stream.fileno(), mode)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def atomic_json(path: Path, value, mode: int = 0o600) -> None:
    atomic_write(path, json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n", mode)


def read_config(path: Path) -> str:
    with path.open("rb") as stream:
        content = stream.read(MAX_CONFIG_BYTES + 1)
    if len(content) > MAX_CONFIG_BYTES:
        raise ConfigError("configuration exceeds 64 KiB")
    try:
        return content.decode("utf-8-sig")
    except UnicodeError:
        raise ConfigError("configuration must be UTF-8") from None


def cache_read(path: Path, layouts: set[str], *, url_digest: str | None = None):
    try:
        with path.open("rb") as stream:
            content = stream.read(4 * MAX_CONFIG_BYTES + 1)
        if len(content) > 4 * MAX_CONFIG_BYTES:
            return None
        data = json.loads(content)
        if not isinstance(data, dict) or data.get("schema") != 1:
            return None
        if url_digest is not None and data.get("url_digest") != url_digest:
            return None
        return revalidate(data["values"], layouts=layouts)
    except (OSError, ValueError, TypeError, KeyError):
        return None


def cache_write(path: Path, values: dict, *, url_digest: str | None = None):
    data = {"schema": 1, "values": values}
    if url_digest is not None:
        data["url_digest"] = url_digest
    atomic_json(path, data)


def local_selection(text: str, defaults: dict, cached: dict | None,
                    layouts: set[str], source: str) -> tuple[dict, dict, list[str], bool]:
    warnings = []
    try:
        raw, warnings = parse(text)
        values, additional = validate(raw, layouts=layouts)
        warnings += additional
        sources = {key: source if key in raw else "default" for key in DEFAULTS}
        return values, sources, warnings, True
    except ConfigError as error:
        warnings.append(f"local configuration rejected: {error}")
        values = copy.deepcopy(cached if cached is not None else defaults)
        fallback = "last-valid-local" if cached is not None else "default"
        sources = {key: fallback for key in DEFAULTS}
        # A stale cache must never authorize SSH or the disk installer.
        for key in ("admin_ssh", "admin_ssh_key", "auto_install"):
            values[key] = copy.deepcopy(DEFAULTS[key])
            sources[key] = "disabled-after-local-error"
        return values, sources, warnings, False


def remote_selection(text: str | None, local: dict, local_sources: dict,
                     cached: dict | None, layouts: set[str]):
    warnings = []
    valid = False
    if text is not None:
        try:
            raw, warnings = parse(text, remote=True)
            values, additional = validate(raw, local=local, layouts=layouts)
            warnings += additional
            sources = {key: "remote" if key in raw else "default" for key in DEFAULTS}
            valid = True
        except ConfigError as error:
            warnings.append(f"remote configuration rejected: {error}")
    else:
        warnings.append("remote configuration unavailable")
    if not valid:
        if local["config_fallback"] == "last_good" and cached is not None:
            values = copy.deepcopy(cached)
            sources = {key: "last-valid-remote" for key in DEFAULTS}
            warnings.append("using the last validated remote configuration")
        else:
            values, sources = copy.deepcopy(local), copy.deepcopy(local_sources)
            warnings.append("using the validated local configuration")
    for key in LOCAL_ONLY:
        values[key] = copy.deepcopy(local[key])
        sources[key] = local_sources[key]
    return values, sources, warnings, valid


def run_helper(command: list[str], timeout: int = 60) -> bool:
    try:
        completed = subprocess.run(command, timeout=timeout, check=False)
        return completed.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def download(url: str, curl: str, directory: Path) -> str | None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=directory, prefix="remote-", delete=False) as stream:
            temporary = Path(stream.name)
        # A URL can contain a private query token. Pass it through curl's stdin
        # config, never argv; escape both special characters in quoted curl
        # config values. The shared validator already rejects URL whitespace.
        quoted_url = url.replace("\\", "\\\\").replace('"', '\\"')
        curl_config = ('url = "' + quoted_url + '"\n').encode("utf-8")
        # Keep the URL out of diagnostic messages. TLS verification stays on.
        completed = subprocess.run([
            curl, "--config", "-", "--fail", "--silent", "--location", "--proto", "=http,https",
            "--proto-redir", "=http,https", "--connect-timeout", "10",
            "--max-time", "30", "--max-filesize", str(MAX_CONFIG_BYTES),
            "--output", str(temporary),
        ], input=curl_config, check=False, stdout=subprocess.DEVNULL,
           stderr=subprocess.DEVNULL, timeout=35)
        if completed.returncode == 0:
            return read_config(temporary)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return None


def mount_local_config(device: Path, mountpoint: Path):
    try:
        if not stat.S_ISBLK(device.stat().st_mode):
            return None, False
    except OSError:
        return None, False
    mountpoint.mkdir(mode=0o700, parents=True, exist_ok=True)
    completed = subprocess.run([
        "mount", "-o", "ro,nodev,nosuid,noexec", "--", str(device), str(mountpoint),
    ], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
    if completed.returncode != 0:
        # A present but unreadable config partition is a local-file error. Do
        # not replace its last validated network settings with factory defaults.
        raise OSError("Could not mount the local configuration partition")
    path = mountpoint / "kiosk.conf"
    return path if path.is_file() else None, True


def boot(args) -> int:
    if os.geteuid() != 0:
        print("[kiosk-config] boot configuration requires root", file=sys.stderr)
        return 1
    args.runtime.mkdir(mode=0o755, parents=True, exist_ok=True)
    args.state.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(args.runtime, 0o755)
    os.chmod(args.state, 0o700)
    layouts = xkb_layouts(args.xkb_rules)
    try:
        default_raw, default_warnings = parse(read_config(args.defaults))
        defaults, messages = validate(default_raw, layouts=layouts)
        default_warnings += messages
    except (OSError, ConfigError):
        defaults = copy.deepcopy(DEFAULTS)
        default_warnings = ["shipped configuration could not be loaded; using built-in defaults"]
    mounted = False
    local_path = args.local
    try:
        if local_path is None:
            local_path, mounted = mount_local_config(args.device, args.mountpoint)
        local_text = read_config(local_path) if local_path is not None else read_config(args.defaults)
        source = "KIOSK_CFG" if local_path is not None else "default-file"
    except (OSError, ValueError, subprocess.TimeoutExpired):
        # Force the normal local validation/fallback path without logging bytes.
        local_text, source = "invalid local configuration", "unreadable-local"
    finally:
        if mounted:
            subprocess.run(["umount", "--", str(args.mountpoint)], check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
    local_cache_path = args.state / "local-last-valid.json"
    local_cache = cache_read(local_cache_path, layouts)
    local, sources, warnings, local_valid = local_selection(
        local_text, defaults, local_cache, layouts, source)
    warnings = default_warnings + warnings
    private_path = args.runtime / "private.json"
    atomic_json(private_path, local)
    network_ok = run_helper([args.system_helper, "network", "--config", str(private_path)], 90)
    if not network_ok:
        warnings.append("network setup failed; see kiosk-config-fetcher service log")

    values, remote_valid, remote_digest = local, False, None
    if local["kiosk_config"]:
        remote_digest = hashlib.sha256(local["kiosk_config"].encode()).hexdigest()
        remote_cache = cache_read(args.state / "remote-last-valid.json", layouts, url_digest=remote_digest)
        text = download(local["kiosk_config"], args.curl, args.runtime)
        values, sources, additional, remote_valid = remote_selection(
            text, local, sources, remote_cache, layouts)
        warnings += additional
    atomic_json(private_path, values)
    atomic_json(args.runtime / "effective.json", public_values(values), 0o644)
    atomic_write(args.effective_text, as_text(values), 0o644)
    # The installer needs the local Wi-Fi/SSH values as well as browser settings.
    # This file is root-only and is never served to the browser.
    install_values = copy.deepcopy(values)
    install_values["auto_install"] = False
    atomic_write(args.runtime / "install.conf", as_text(install_values, private=True))
    system_ok = run_helper([args.system_helper, "system", "--config", str(private_path)], 60)
    if not system_ok:
        warnings.append("system settings were not fully applied; see kiosk-config-fetcher service log")
    policy_ok = run_helper([args.policy_helper, "--config", str(args.runtime / "effective.json")], 30)
    report = {
        "schema": 1, "settings": redacted_values(values), "sources": sources,
        "warnings": warnings,
        "application": {"network": network_ok, "system": system_ok, "browser_policy": policy_ok},
    }
    atomic_json(args.runtime / "config-report.json", report, 0o644)
    for message in warnings:
        print(f"[kiosk-config] {message}", file=sys.stderr)
    if not policy_ok:
        print("[kiosk-config] browser policy could not be applied; browser startup is blocked", file=sys.stderr)
        return 1
    if local_valid:
        cache_write(local_cache_path, local)
    if remote_valid:
        cache_write(args.state / "remote-last-valid.json", values, url_digest=remote_digest)
    if values["config_log"] == "info":
        print("[kiosk-config] validated settings applied; report: /run/kiosk/config-report.json")
        print("[kiosk-config] " + json.dumps({"settings": redacted_values(values), "sources": sources},
                                             ensure_ascii=False, sort_keys=True))
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--boot", action="store_true")
    action.add_argument("--check", type=Path, metavar="FILE")
    action.add_argument("--report", action="store_true")
    parser.add_argument("--defaults", type=Path, default=Path("/etc/kiosk/default.conf"))
    parser.add_argument("--local", type=Path)
    parser.add_argument("--device", type=Path, default=Path("/dev/disk/by-label/KIOSK_CFG"))
    parser.add_argument("--mountpoint", type=Path, default=Path("/run/kiosk-config-mount"))
    parser.add_argument("--runtime", type=Path, default=Path("/run/kiosk"))
    parser.add_argument("--state", type=Path, default=Path("/var/lib/kiosk/config"))
    parser.add_argument("--effective-text", type=Path, default=Path("/etc/kiosk/config"))
    parser.add_argument("--xkb-rules", type=Path, default=Path("/etc/kiosk/xkb-rules.xml"))
    parser.add_argument("--system-helper", default="/run/current-system/sw/bin/kiosk-system-settings")
    parser.add_argument("--policy-helper", default="/run/current-system/sw/bin/kiosk-browser-policy")
    parser.add_argument("--curl", default="curl")
    args = parser.parse_args(argv)
    try:
        if args.check is not None:
            raw, warnings = parse(read_config(args.check))
            values, additional = validate(raw, layouts=xkb_layouts(args.xkb_rules))
            print(json.dumps({"valid": True, "warnings": warnings + additional,
                              "settings": redacted_values(values)}, ensure_ascii=False, indent=2))
            return 0
        if args.report:
            print((args.runtime / "config-report.json").read_text(encoding="utf-8"), end="")
            return 0
        return boot(args)
    except ConfigError as error:
        print(f"[kiosk-config] {error}", file=sys.stderr)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        print("[kiosk-config] could not read or publish configuration", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
