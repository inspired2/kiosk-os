#!/usr/bin/env python3
"""Prepare key-only admin login as an sshd systemd ExecCondition.

Exit 0 permits sshd to start. Exit 1 skips it when SSH is disabled or the
effective configuration cannot be validated. No configuration is executed.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import os
from pathlib import Path
import secrets
import stat
import struct
import subprocess
import sys


MAX_CONFIG_BYTES = 1024 * 1024
MAX_KEY_BYTES = 8192
MAX_KEYS = 32
KEYGEN_TIMEOUT = 3
AUTHORIZED_KEYS = "authorized_keys"
SETTINGS = {"admin_ssh", "admin_ssh_key", "admin_ssh_port"}
KEY_FIELDS = {
    "ssh-ed25519": 1,
    "ssh-rsa": 2,
    "ecdsa-sha2-nistp256": 2,
    "ecdsa-sha2-nistp384": 2,
    "ecdsa-sha2-nistp521": 2,
    "sk-ssh-ed25519@openssh.com": 2,
    "sk-ecdsa-sha2-nistp256@openssh.com": 3,
}


class SSHConfigError(Exception):
    """A reason safe to log without configuration values or key material."""


def read_settings(path: Path) -> tuple[dict[str, str], list[str]]:
    # O_NONBLOCK prevents a malformed configuration path from blocking on a
    # FIFO. Only a regular file is accepted, with a bounded UTF-8 read.
    fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise SSHConfigError("effective kiosk configuration is not a regular file")
        data = source.read(MAX_CONFIG_BYTES + 1)
    if len(data) > MAX_CONFIG_BYTES:
        raise SSHConfigError("effective kiosk configuration exceeds the size limit")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeError:
        raise SSHConfigError("effective kiosk configuration is not valid UTF-8") from None

    settings, keys = {}, []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        key = key.strip()
        if key not in SETTINGS:
            if not separator and line.split(None, 1)[0] in SETTINGS:
                raise SSHConfigError("an SSH setting is missing its '=' separator")
            continue
        if not separator:
            raise SSHConfigError("an SSH setting is missing its '=' separator")
        value = value.strip()
        if key == "admin_ssh_key":
            if len(keys) >= MAX_KEYS:
                raise SSHConfigError(f"at most {MAX_KEYS} admin_ssh_key entries are allowed")
            keys.append(value)
        elif key in settings:
            raise SSHConfigError(f"{key} must occur only once")
        else:
            settings[key] = value
    return settings, keys


def normalize_key(value: str) -> str:
    """Accept one plain public key, not authorized_keys options or a certificate."""
    if (len(value.encode("utf-8")) > MAX_KEY_BYTES
            or any(ord(char) < 32 and char != "\t" for char in value)):
        raise ValueError("Invalid key line")
    fields = value.split(None, 2)
    if len(fields) < 2 or fields[0] not in KEY_FIELDS:
        raise ValueError("Unsupported public key")
    kind, encoded = fields[:2]
    try:
        blob = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise ValueError("Invalid public key encoding") from None
    if base64.b64encode(blob).decode("ascii") != encoded:
        raise ValueError("Noncanonical public key encoding")

    # Consume the exact SSH wire-format strings. ssh-keygen verifies the
    # cryptographic fields next; this also rejects trailing garbage that some
    # key readers otherwise tolerate after a valid blob.
    position = 0
    parts = []
    for unused in range(1 + KEY_FIELDS[kind]):
        if position + 4 > len(blob):
            raise ValueError("Truncated public key")
        length = struct.unpack_from(">I", blob, position)[0]
        position += 4
        if length == 0 or position + length > len(blob):
            raise ValueError("Invalid public key field")
        parts.append(blob[position:position + length])
        position += length
    if position != len(blob) or parts[0] != kind.encode("ascii"):
        raise ValueError("Public key type or length mismatch")
    if "ed25519" in kind and len(parts[1]) != 32:
        raise ValueError("Invalid Ed25519 public key")
    # Comments are deliberately omitted: only the validated type and key
    # material become an authorized_keys line.
    return f"{kind} {encoded}"


def validate_keys(values: list[str], ssh_keygen: str) -> list[str]:
    if not values:
        raise SSHConfigError("admin_ssh=yes requires at least one admin_ssh_key")
    if not Path(ssh_keygen).is_absolute():
        raise SSHConfigError("SSH public-key validator must use an absolute path")
    keys, seen = [], set()
    for number, value in enumerate(values, 1):
        try:
            key = normalize_key(value)
        except ValueError:
            raise SSHConfigError(f"admin_ssh_key entry {number} is invalid or unsupported") from None
        if key in seen:
            continue
        try:
            result = subprocess.run(
                [ssh_keygen, "-l", "-f", "-"], input=(key + "\n").encode("ascii"),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=KEYGEN_TIMEOUT, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            raise SSHConfigError("SSH public-key validator is unavailable or timed out") from None
        if result.returncode != 0:
            raise SSHConfigError(f"admin_ssh_key entry {number} is invalid or unsupported")
        keys.append(key)
        seen.add(key)
    return keys


def write_keys(directory: int, keys: list[str]) -> None:
    name = ".authorized_keys." + secrets.token_hex(8)
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW,
                 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as target:
            target.write(("\n".join(keys) + "\n").encode("ascii"))
            target.flush()
            # sshd reads this public-key file as admin. The root-owned file
            # must be readable even when the service has UMask=0077.
            os.fchmod(target.fileno(), 0o644)
        os.replace(name, AUTHORIZED_KEYS, src_dir_fd=directory, dst_dir_fd=directory)
    finally:
        try:
            os.unlink(name, dir_fd=directory)
        except FileNotFoundError:
            pass


def prepare(config: Path, state_dir: Path, ssh_keygen: str) -> int:
    directory = os.open(state_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        info = os.fstat(directory)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o755:
            raise SSHConfigError("unsafe SSH runtime directory ownership or permissions")
        # Every start replaces the full key set. Invalid, removed or disabled
        # configuration cannot leave keys from a previous successful start.
        try:
            os.unlink(AUTHORIZED_KEYS, dir_fd=directory)
        except FileNotFoundError:
            pass

        settings, values = read_settings(config)
        enabled = settings.get("admin_ssh", "no")
        if enabled == "no":
            raise SSHConfigError("SSH is disabled by configuration")
        if enabled != "yes":
            raise SSHConfigError("admin_ssh must be yes or no")
        if settings.get("admin_ssh_port", "22") != "22":
            raise SSHConfigError("admin_ssh_port supports only port 22 in this build")
        keys = validate_keys(values, ssh_keygen)
        write_keys(directory, keys)
        return len(keys)
    finally:
        os.close(directory)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("/etc/kiosk/config"))
    parser.add_argument("--state-dir", type=Path, default=Path("/run/kiosk-admin-ssh"))
    parser.add_argument("--ssh-keygen", default="/run/current-system/sw/bin/ssh-keygen")
    args = parser.parse_args(argv)
    try:
        count = prepare(args.config, args.state_dir, args.ssh_keygen)
    except SSHConfigError as error:
        print(f"[kiosk-ssh] {error}; sshd will not start", file=sys.stderr)
        return 1
    except OSError:
        # Do not log paths, key material, credentials or other configuration.
        print("[kiosk-ssh] Cannot read configuration or prepare runtime keys; sshd will not start",
              file=sys.stderr)
        return 1
    print(f"[kiosk-ssh] SSH enabled for admin on port 22 with {count} public key(s)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
