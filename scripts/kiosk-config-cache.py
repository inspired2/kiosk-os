#!/usr/bin/env python3
"""Select remote kiosk settings and retain the last successfully applied file.

The systemd config fetcher calls ``select`` before applying settings and
``commit`` afterwards. A pending response is never itself a fallback. Only
the private, atomically published cache is eligible on a later boot.
"""

import argparse
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
from urllib.parse import urlsplit


MAX_CONFIG_BYTES = 1024 * 1024
MAX_CACHE_BYTES = 4 * MAX_CONFIG_BYTES
MAX_URL_LENGTH = 8192
LOCAL_ONLY = frozenset({"auto_install", "boot_diagnostics", "kiosk_config"})
KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*\Z")


class InvalidConfig(ValueError):
    pass


def log(message):
    # Do not log configuration values, URLs, credentials or curl's stderr.
    print(f"[kiosk-config] {message}", flush=True)


def read_bounded(path, limit):
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise InvalidConfig("configuration is too large")
    return data


def normalize_remote(data):
    """Check the file structure without inventing a new settings schema.

    Consumer-specific value validation remains in the browser, SSH and USB
    services. In particular, retain unknown/planned keys and repeated SSH keys.
    """
    if len(data) > MAX_CONFIG_BYTES:
        raise InvalidConfig("configuration is too large")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeError as error:
        raise InvalidConfig("configuration is not UTF-8") from error
    if any(ord(character) < 32 and character not in "\r\n\t"
           for character in text):
        raise InvalidConfig("configuration contains control characters")
    entries = []
    seen = set()
    homepage = None
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not separator or not KEY.fullmatch(key):
            raise InvalidConfig("configuration contains a malformed setting")
        if key in seen and key != "admin_ssh_key":
            raise InvalidConfig("configuration contains a repeated setting")
        seen.add(key)
        if key == "homepage":
            homepage = value
        if key not in LOCAL_ONLY:
            entries.append(f"{key}={value}\n")
    if not homepage:
        raise InvalidConfig("configuration has no homepage")
    return "".join(entries)


def valid_url(url):
    if not isinstance(url, str) or not url or len(url) > MAX_URL_LENGTH:
        return False
    if any(character.isspace() or ord(character) < 32 for character in url):
        return False
    try:
        parts = urlsplit(url)
        return parts.scheme in {"http", "https"} and bool(parts.hostname)
    except ValueError:
        return False


def bootstrap(data):
    text = data.decode("utf-8-sig")
    urls = []
    diagnostics = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if not separator:
            continue
        key, value = key.strip(), value.strip()
        if key == "kiosk_config":
            # The previous shell loader accepted a quoted bootstrap URL via
            # xargs. Retain that form without shell parsing or expansion.
            if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
                value = value[1:-1]
            urls.append(value)
        elif key == "boot_diagnostics":
            diagnostics.append(f"boot_diagnostics={value}\n")
    if not urls or urls == [""]:
        return None, ""
    if len(urls) != 1 or not valid_url(urls[0]):
        raise InvalidConfig("invalid local remote configuration URL")
    # Installation copies the effective file onto KIOSK_CFG. Preserve its
    # bootstrap authority even if the remote response omits or changes it.
    return urls[0], f"kiosk_config={urls[0]}\n" + "".join(diagnostics)


def private_directory(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
        raise OSError("cache directory is not privately owned")
    path.chmod(0o700)


def atomic_write(path, data):
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    temporary = Path(temporary)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


def load_record(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) & 0o077):
        raise InvalidConfig("cache file is not private")
    record = json.loads(read_bounded(path, MAX_CACHE_BYTES))
    if (not isinstance(record, dict) or type(record.get("version")) is not int
            or record["version"] != 1 or not valid_url(record.get("url"))
            or not isinstance(record.get("config"), str)):
        raise InvalidConfig("invalid cache record")
    record["config"] = normalize_remote(record["config"].encode("utf-8"))
    return record


def record_bytes(url, config):
    return (json.dumps({"version": 1, "url": url, "config": config},
                       ensure_ascii=False) + "\n").encode("utf-8")


def download(curl, url, directory):
    descriptor, temporary = tempfile.mkstemp(prefix=".remote-config-", dir=directory)
    os.close(descriptor)
    temporary = Path(temporary)
    try:
        try:
            completed = subprocess.run(
                [curl, "-sfL", url, "-o", str(temporary),
                 "--connect-timeout", "10", "--max-time", "30",
                 "--max-filesize", str(MAX_CONFIG_BYTES),
                 "--proto", "=http,https", "--proto-redir", "=http,https"],
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                timeout=35, check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            log("Remote config fetch failed")
            return None
        if completed.returncode:
            log(f"Remote config fetch failed (curl exit {completed.returncode})")
            return None
        try:
            return normalize_remote(read_bounded(temporary, MAX_CONFIG_BYTES))
        except (OSError, ValueError):
            log("Remote config rejected: invalid configuration file")
            return None
    finally:
        temporary.unlink(missing_ok=True)


def select(config, curl, cache_dir, pending):
    # A previous interrupted application must never leave a promotable record.
    try:
        pending.unlink(missing_ok=True)
    except NotADirectoryError:
        # A non-directory parent cannot contain a stale pending record. A
        # fresh remote configuration can still be used without caching it.
        log("Warning: remote config staging directory is unavailable")
    try:
        url, local_settings = bootstrap(read_bounded(config, MAX_CONFIG_BYTES))
    except (OSError, ValueError):
        log("Cannot read remote bootstrap settings; using local")
        return
    if url is None:
        return

    log("Fetching remote config")
    remote = download(curl, url, config.parent)
    if remote is not None:
        atomic_write(config, (remote + local_settings).encode("utf-8"))
        log("Remote config loaded")
        try:
            private_directory(pending.parent)
            atomic_write(pending, record_bytes(url, remote))
        except OSError:
            try:
                pending.unlink(missing_ok=True)
            except OSError:
                pass
            log("Warning: could not stage remote config for persistence")
        return

    try:
        directory = cache_dir.lstat()
        if (not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.geteuid()
                or stat.S_IMODE(directory.st_mode) & 0o077):
            raise InvalidConfig("cache directory is not private")
        cached = load_record(cache_dir / "last-good.json")
        if cached["url"] != url:
            raise InvalidConfig("cache belongs to another source")
    except (OSError, ValueError):
        log("No usable saved remote configuration; using local")
        return
    atomic_write(config, (cached["config"] + local_settings).encode("utf-8"))
    log("Using last known good remote configuration")


def commit(cache_dir, pending):
    if not pending.exists():
        return
    try:
        record = load_record(pending)
        private_directory(cache_dir)
        atomic_write(cache_dir / "last-good.json",
                     record_bytes(record["url"], record["config"]))
        log("Saved last known good remote configuration")
    except (OSError, ValueError):
        log("Warning: could not persist remote configuration")
    finally:
        try:
            pending.unlink(missing_ok=True)
        except OSError:
            log("Warning: could not remove staged remote configuration")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="action", required=True)
    select_parser = subcommands.add_parser("select")
    select_parser.add_argument("--config", required=True, type=Path)
    select_parser.add_argument("--curl", required=True)
    for command in (select_parser, subcommands.add_parser("commit")):
        command.add_argument("--cache-dir", required=True, type=Path)
        command.add_argument("--pending", required=True, type=Path)
    args = parser.parse_args()
    try:
        if args.action == "select":
            select(args.config, args.curl, args.cache_dir, args.pending)
        else:
            commit(args.cache_dir, args.pending)
    except OSError:
        log("Unable to publish effective configuration")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
