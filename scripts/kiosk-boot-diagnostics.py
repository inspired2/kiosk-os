#!/usr/bin/env python3
"""Opt-in, offline boot reports on the kiosk's own FAT configuration volume."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import selectors
import signal
import stat
import subprocess
import sys
import threading
import time
import uuid


MAX_CONFIG = 1024 * 1024
MAX_REPORT = 1024 * 1024
TRUNCATED = b"\n[report size limit reached]\n"
STATE_FILES = {"enabled", "local-config", "mount-state"}
UNITS = (
    "initrd-switch-root.service", "initrd-switch-root.target",
    "plymouth-start.service", "plymouth-quit.service", "plymouth-quit-wait.service",
    "systemd-logind.service", "network-online.target", "dhcpcd.service",
    "dhcpcd-wait-online.service", "systemd-networkd-wait-online.service",
    "kiosk-config-fetcher.service", "kiosk-installer-gate.service",
    "cage-tty1.service", "sshd.service",
)
LOG_UNITS = (
    "initrd-switch-root.service", "plymouth-start.service",
    "plymouth-quit.service", "plymouth-quit-wait.service",
    "systemd-logind.service", "cage-tty1.service",
)


class DiagnosticError(Exception):
    pass


def opted_in(data: bytes) -> bool:
    """Only a literal local setting enables capture; never interpret its values."""
    if len(data) > MAX_CONFIG:
        return False
    enabled = False
    for line in data.removeprefix(b"\xef\xbb\xbf").splitlines():
        line = line.strip()
        if not line or line.startswith(b"#"):
            continue
        key, separator, value = line.partition(b"=")
        if separator and key.strip() == b"boot_diagnostics":
            enabled = value.strip() == b"yes"
    return enabled


def redact(text: str) -> str:
    text = re.sub(r"(?im)\b(?:ssh-(?:rsa|ed25519)|ecdsa-sha2-\S+|sk-\S+)\s+"
                  r"[A-Za-z0-9+/=]+[^\r\n]*", "[SSH key redacted]", text)
    text = re.sub(r"(?im)(\b(?:SerialNumber|Serial Number|ID_SERIAL(?:_SHORT)?)\s*[:=]\s*)"
                  r"[^\r\n]*", r"\1[redacted]", text)
    # Session stderr can mention a selected file without a file:// scheme.
    # Preserve quoted error context, but redact the rest of an unquoted line:
    # spaces in USB labels and filenames are not reliable path delimiters.
    # Handle file URIs before generic URLs, which stop at spaces/apostrophes
    # and would otherwise leave a private filename suffix in the report.
    text = re.sub(r"(?i)([\"'])file://[^\r\n]*\1", r"\1[path redacted]\1", text)
    text = re.sub(r"(?i)\bfile://[^\r\n]*", "[path redacted]", text)
    private_path = r"/(?:home|root|media|mnt|run/(?:media|kiosk-session|user/[0-9]+/doc))"
    text = re.sub(rf"([\"']){private_path}(?:/[^\r\n]*)?\1",
                  r"\1[path redacted]\1", text)
    text = re.sub(rf"(?<![\w/]){private_path}(?:/[^\r\n]*|(?=$|[\s:]))",
                  "[path redacted]", text)
    return re.sub(r"(?i)\b[a-z][a-z0-9+.-]*://[^\s<>\"']+", "[URL redacted]", text)


def add_report(report: bytes, text: str) -> bytes:
    if report.endswith(TRUNCATED):
        return report
    result = report + redact(text).encode("utf-8", errors="replace")
    if len(result) > MAX_REPORT:
        result = result[:MAX_REPORT - len(TRUNCATED)] + TRUNCATED
    return result


def run_command(command, *, timeout=4.0, limit=32768, stop=None):
    """Bound both elapsed time and captured bytes, including noisy failures."""
    output = bytearray()
    reason = ""
    process = subprocess.Popen(command, stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               start_new_session=True)
    deadline = time.monotonic() + timeout

    def kill():
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    try:
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            while selector.get_map():
                if stop is not None and stop.is_set():
                    reason = "interrupted"
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    reason = "timed out"
                    break
                if not selector.select(min(0.1, remaining)):
                    continue
                chunk = os.read(process.stdout.fileno(), min(8192, limit + 1 - len(output)))
                if not chunk:
                    selector.unregister(process.stdout)
                    break
                output.extend(chunk)
                if len(output) > limit:
                    del output[limit:]
                    reason = "output limit reached"
                    break
        if reason:
            kill()
        try:
            process.wait(timeout=max(0.0, deadline - time.monotonic()) if not reason else 0.25)
        except subprocess.TimeoutExpired:
            reason = reason or "timed out"
            kill()
            try:
                process.wait(timeout=0.25)
            except subprocess.TimeoutExpired:
                pass
        text = output.decode("utf-8", errors="replace")
        if reason:
            text += f"\n[{reason}]\n"
        return process.returncode if not reason else -1, text
    finally:
        if process.poll() is None:
            kill()
        process.stdout.close()


def read_file(path: Path, limit: int, *, nofollow=False) -> bytes:
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK
    if nofollow:
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise DiagnosticError("Expected a regular file")
        result = bytearray()
        while len(result) <= limit:
            chunk = os.read(fd, min(65536, limit + 1 - len(result)))
            if not chunk:
                break
            result.extend(chunk)
        if len(result) > limit:
            raise DiagnosticError("File exceeds its size limit")
        return bytes(result)
    finally:
        os.close(fd)


def private_directory(path: Path, *, create=False) -> int:
    if create:
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            pass
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    info = os.fstat(fd)
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        os.close(fd)
        raise DiagnosticError("Diagnostic directory is not private")
    return fd


def atomic_write(directory: Path, name: str, data: bytes):
    """Replace only a regular report/state file, never follow output symlinks."""
    if name not in STATE_FILES | {"boot.txt"}:
        raise DiagnosticError("Unexpected output filename")
    fd = private_directory(directory)
    temporary = f".{name}.{uuid.uuid4().hex}.tmp"
    created = False
    try:
        try:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
                raise DiagnosticError("Output is not an owned regular file")
        except FileNotFoundError:
            pass
        out = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                      os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=fd)
        created = True
        with os.fdopen(out, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, name, src_dir_fd=fd, dst_dir_fd=fd)
        created = False
        os.fsync(fd)
    finally:
        if created:
            os.unlink(temporary, dir_fd=fd)
        os.close(fd)


def mounts():
    result = []
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        before, separator, after = line.partition(" - ")
        fields = before.split()
        tail = after.split()
        if not separator or len(fields) < 6 or not tail:
            continue
        path = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), fields[4])
        result.append((path, fields[2], tail[0]))
    return result


class Diagnostics:
    def __init__(self, arguments, *, runner=run_command, mount_reader=mounts):
        self.args = arguments
        self.state = Path(arguments.state_dir)
        self.mountpoint = self.state / "mount"
        self.runner = runner
        self.mount_reader = mount_reader
        self.stop = threading.Event()
        self.phase = "initializing"

    def progress(self, phase, message):
        self.phase = phase
        print(f"[kiosk-diagnostics] {phase}: {message}", file=sys.stderr, flush=True)

    def failure(self, error):
        detail = (str(error) if isinstance(error, DiagnosticError) else
                  f"{type(error).__name__} (errno={error.errno})" if isinstance(error, OSError) else
                  type(error).__name__)
        self.progress(self.phase, f"Capture unavailable: {detail}; normal boot can continue.")

    def command(self, tool, *arguments, timeout=4.0, limit=32768, cleanup=False):
        code, output = self.runner([getattr(self.args, tool), *map(str, arguments)],
                                   timeout=timeout, limit=limit, stop=None if cleanup else self.stop)
        if code != 0 and tool in {"mount", "umount", "udevadm"}:
            detail = redact(output).encode("utf-8", errors="replace")[:1024].decode("utf-8", errors="ignore")
            self.progress(self.phase, f"{tool} exited {code}; bounded output follows:\n{detail}")
        return code, output

    def remove_state(self, name):
        if name not in STATE_FILES:
            raise DiagnosticError("Unexpected state filename")
        fd = private_directory(self.state)
        try:
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                return
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
                raise DiagnosticError("State is not an owned regular file")
            os.unlink(name, dir_fd=fd)
            os.fsync(fd)
        finally:
            os.close(fd)

    def mounted(self):
        return next((entry for entry in self.mount_reader()
                     if entry[0] == str(self.mountpoint)), None)

    def owned_mount(self):
        fd = private_directory(self.state)
        os.close(fd)
        try:
            number = read_file(self.state / "mount-state", 64, nofollow=True).decode("ascii")
        except FileNotFoundError:
            return False
        return bool(re.fullmatch(r"[0-9]+:[0-9]+", number)) and self.mounted() == (
            str(self.mountpoint), number, "vfat")

    def mount(self, device_number, writable):
        self.progress("mount-rw" if writable else "mount-ro",
                      "Opening KIOSK_CFG read-write." if writable else "Opening KIOSK_CFG read-only.")
        if self.mounted():
            raise DiagnosticError("Diagnostic mountpoint is already in use")
        # Record intent before mount, so a partially successful helper can be cleaned up.
        atomic_write(self.state, "mount-state", device_number.encode("ascii"))
        options = ("rw" if writable else "ro") + ",nosuid,nodev,noexec,uid=0,gid=0,umask=077"
        code, unused = self.command("mount", "-t", "vfat", "-o", options, "--",
                                    self.args.device, self.mountpoint, timeout=3.0, limit=8192)
        if code != 0 or self.mounted() != (str(self.mountpoint), device_number, "vfat"):
            raise DiagnosticError("Configuration volume could not be mounted")

    def cleanup(self):
        self.progress("cleanup", "Checking for an owned diagnostic mount to release.")
        try:
            fd = private_directory(self.state)
            os.close(fd)
            device_number = read_file(self.state / "mount-state", 64, nofollow=True).decode("ascii")
        except FileNotFoundError:
            return True
        current = self.mounted()
        if current is None:
            self.remove_state("mount-state")
            return True
        if current != (str(self.mountpoint), device_number, "vfat"):
            raise DiagnosticError("Refusing to unmount an unrelated filesystem")
        code, unused = self.command("umount", "--", self.mountpoint,
                                    timeout=3.0, limit=8192, cleanup=True)
        if self.mounted() is None:
            self.remove_state("mount-state")
            self.progress("cleanup", "Owned diagnostic mount released.")
            return True
        # Retain ownership state for ExecStopPost to retry; never force/lazily unmount.
        return False

    def checkpoint(self):
        def metadata(path, limit=4096):
            try:
                return read_file(Path(path), limit).decode("utf-8", errors="replace").strip()
            except (OSError, DiagnosticError):
                return "unavailable"

        uname = os.uname()
        return add_report(b"", "KIOSK BOOT DIAGNOSTICS\nformat=1\nstage=prepared\n"
                          f"boot_id={metadata('/proc/sys/kernel/random/boot_id', 128)}\n"
                          f"kernel={uname.sysname} {uname.release} {uname.machine}\n"
                          f"dmi_product={metadata('/sys/class/dmi/id/product_name', 256)}\n"
                          f"version={metadata(self.args.version_file)}\n"
                          f"build_identity={metadata(self.args.build_id_file)}\n")

    def write_report(self, report):
        self.progress("write-report", "Writing the bounded diagnostic report.")
        if not self.owned_mount():
            raise DiagnosticError("Report volume is not the owned diagnostic mount")
        directory = self.mountpoint / "KIOSK_DIAGNOSTICS"
        fd = private_directory(directory, create=True)
        os.close(fd)
        atomic_write(directory, "boot.txt", report)

    def prepare(self):
        self.progress("prepare", "Main-system checkpoint reached; preparing optional boot diagnostics.")
        fd = private_directory(self.state, create=True)
        os.close(fd)
        for name in ("enabled", "local-config"):
            self.remove_state(name)
        if not self.cleanup():
            raise DiagnosticError("Previous diagnostic mount is still busy")
        self.progress("device-discovery", "Waiting briefly for local device discovery.")
        self.command("udevadm", "settle", "--timeout=4", timeout=4.0, limit=8192)
        try:
            device = os.stat(self.args.device)
        except FileNotFoundError:
            self.progress("device-missing", "KIOSK_CFG device not found; capture disabled.")
            return False
        if not stat.S_ISBLK(device.st_mode):
            self.progress("device-invalid", "KIOSK_CFG does not resolve to a block device; capture disabled.")
            return False
        number = f"{os.major(device.st_rdev)}:{os.minor(device.st_rdev)}"
        if any(entry[1] == number for entry in self.mount_reader()):
            raise DiagnosticError("Configuration volume is already mounted elsewhere")
        fd = private_directory(self.mountpoint, create=True)
        os.close(fd)
        success = False
        try:
            self.mount(number, False)
            self.progress("read-config", "Reading the local kiosk.conf opt-in.")
            try:
                config = read_file(self.mountpoint / "kiosk.conf", MAX_CONFIG, nofollow=True)
            except FileNotFoundError:
                self.progress("config-missing", "Local kiosk.conf not found; capture disabled.")
                return False
            if not opted_in(config):
                self.progress("disabled", "Local boot diagnostics are disabled.")
                return False
            self.phase = "save-config-snapshot"
            atomic_write(self.state, "local-config", config)
            self.progress("snapshot-ready", "Private local configuration snapshot is ready.")
            if not self.cleanup():
                raise DiagnosticError("Read-only configuration mount is still busy")
            self.mount(number, True)
            self.write_report(self.checkpoint())
            self.progress("first-report-written", "Initial boot report written to KIOSK_CFG.")
            self.phase = "enable-capture"
            atomic_write(self.state, "enabled", b"yes\n")
            success = True
            return True
        finally:
            if not success:
                failed_phase = self.phase
                self.remove_state("enabled")
                self.remove_state("local-config")
                self.cleanup()
                self.phase = failed_phase

    def graphics(self):
        lines = []
        for device in sorted(Path("/dev/dri").glob("*"))[:32]:
            info = device.lstat()
            lines.append(f"{device.name}: mode={stat.filemode(info.st_mode)} uid={info.st_uid} gid={info.st_gid}")
        for entry in sorted(Path("/sys/class/drm").glob("*"))[:64]:
            status_file = entry / "status"
            if status_file.is_file():
                lines.append(f"{entry.name}: status={read_file(status_file, 128).decode(errors='replace').strip()}")
            driver = entry / "device/driver"
            if driver.is_symlink():
                lines.append(f"{entry.name}: driver={driver.resolve().name}")
        return "\n".join(lines) or "No DRM devices or connectors found."

    def snapshot(self):
        properties = "Id,LoadState,ActiveState,SubState,Result,MainPID,ExecMainCode,ExecMainStatus,NRestarts,StateChangeTimestampMonotonic"
        journal = ["--boot", "--no-pager", "--output=short-monotonic", "--lines=500"]
        captures = [
            ("service states", "systemctl", ["show", "--no-pager", f"--property={properties}", *UNITS], 32768),
            ("pending jobs", "systemctl", ["list-jobs", "--no-pager", "--no-legend"], 16384),
            ("kernel journal", "journalctl", [*journal, "--dmesg"], 98304),
            ("kernel graphics/firmware journal", "journalctl", [*journal[:-1], "--lines=300", "--dmesg",
                r"--grep=(?i)drm|i915|\bxe\b|firmware|framebuffer"], 32768),
            ("display/session journal", "journalctl", [*journal, *[arg for unit in LOG_UNITS for arg in ("-u", unit)]], 98304),
            # PAMName=cage may attribute output to session-*.scope instead of
            # cage-tty1.service. Query the inherited stdout/stderr stream tag
            # separately: adding -u here would hide those messages again.
            ("kiosk session output", "journalctl", [*journal,
                "_TRANSPORT=stdout", "SYSLOG_IDENTIFIER=kiosk-session"], 98304),
            ("PCI graphics and drivers", "lspci", ["-nnk"], 32768),
            ("process names (no arguments)", "ps", ["-e", "-o", "pid=,ppid=,stat=,comm="], 32768),
        ]
        for title, tool, arguments, limit in captures:
            if self.stop.is_set():
                break
            try:
                code, text = self.command(tool, *arguments, limit=limit)
            except OSError:
                code, text = -1, "Command unavailable.\n"
            yield f"\n--- {title}; exit={code} ---\n{text}\n"
        if not self.stop.is_set():
            try:
                text = self.graphics()
            except (OSError, DiagnosticError):
                text = "Graphics metadata unavailable."
            yield f"\n--- DRM devices/connectors ---\n{text}\n"

    def collect(self, intervals=(0, 30, 90)):
        self.phase = "collect"
        try:
            try:
                fd = private_directory(self.state)
                os.close(fd)
            except FileNotFoundError:
                return
            try:
                enabled = read_file(self.state / "enabled", 32, nofollow=True) == b"yes\n"
            except FileNotFoundError:
                return
            if not enabled or not self.owned_mount():
                return
            self.progress("collect", "Collecting bounded boot snapshots.")
            report = self.checkpoint()
            started = time.monotonic()
            for elapsed in intervals:
                if self.stop.wait(max(0.0, started + elapsed - time.monotonic())):
                    break
                report = add_report(report, f"\n=== snapshot target={elapsed}s; elapsed={time.monotonic() - started:.1f}s ===\n")
                for section in self.snapshot():
                    report = add_report(report, section)
                self.write_report(report)
            report = add_report(report, "\nCapture stopped.\n" if self.stop.is_set() else "\nCapture complete.\n")
            self.write_report(report)
            self.progress("complete", "Boot diagnostic collection stopped." if self.stop.is_set()
                          else "Boot diagnostic collection complete.")
        finally:
            failed_phase = self.phase
            self.cleanup()
            self.phase = failed_phase


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument("mode", choices=("prepare", "collect", "cleanup"))
    result.add_argument("--device", default="/dev/disk/by-label/KIOSK_CFG")
    result.add_argument("--state-dir", default="/run/kiosk-boot-diagnostics")
    result.add_argument("--version-file", default="/etc/kiosk/version")
    result.add_argument("--build-id-file", default="/etc/kiosk/build-identity")
    for tool in ("mount", "umount", "udevadm", "systemctl", "journalctl", "lspci", "ps"):
        result.add_argument("--" + tool)
    return result


def main(argv=None):
    arguments_parser = parser()
    arguments = arguments_parser.parse_args(argv)
    required = {"prepare": ("mount", "umount", "udevadm"),
                "collect": ("umount", "systemctl", "journalctl", "lspci", "ps"),
                "cleanup": ("umount",)}[arguments.mode]
    for name in (*required, "device", "state_dir", "version_file", "build_id_file"):
        value = getattr(arguments, name)
        if not value or not Path(value).is_absolute():
            arguments_parser.error(f"--{name.replace('_', '-')} must be an absolute path")
    if os.geteuid() != 0:
        print("[kiosk-diagnostics] Root privileges are required.", file=sys.stderr)
        return 1
    diagnostics = Diagnostics(arguments)
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda unused_signum, unused_frame: diagnostics.stop.set())
    try:
        getattr(diagnostics, arguments.mode)()
    except (OSError, ValueError, DiagnosticError) as error:
        # Diagnostics are best-effort and must not become a boot dependency failure.
        diagnostics.failure(error)
        try:
            diagnostics.cleanup()
        except (OSError, ValueError, DiagnosticError) as cleanup_error:
            diagnostics.failure(cleanup_error)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
