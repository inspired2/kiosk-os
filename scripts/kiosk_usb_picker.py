"""Filesystem boundary for the kiosk's USB-only chooser.

This module deliberately has no GTK or portal dependency. Only real, read-only
mounts created under the automounter's trusted directory can become devices.
Every traversal is relative to an open directory descriptor, never a path from
an application, and symbolic links and foreign mounts are rejected.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import re
import stat
from typing import Callable, Iterator, Sequence


USB_ROOT = Path("/run/media/kiosk")
FILESYSTEMS = frozenset(("vfat", "exfat", "ntfs3"))
REQUIRED_OPTIONS = frozenset(("ro", "nodev", "nosuid", "noexec"))
MAX_MOUNTINFO_BYTES = 4 * 1024 * 1024
MAX_ENTRIES = 100000
MAX_SELECTION = 10000
MAX_PREVIEW_BYTES = 128 * 1024 * 1024
_ESCAPES = {"040": " ", "011": "\t", "012": "\n", "134": "\\"}
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
_PATH_FLAGS = os.O_PATH | os.O_CLOEXEC | os.O_NOFOLLOW


class PickerError(Exception):
    """A chooser operation could not safely complete."""


class DeviceUnavailable(PickerError):
    """The selected drive is absent, replaced, or outside the mount policy."""


class InvalidSelection(PickerError):
    """The requested path or file type is not permitted."""


class DirectoryTooLarge(PickerError):
    """A directory exceeded the bounded listing size."""


@dataclass(frozen=True)
class MountRecord:
    mount_id: int
    parent_id: int
    major: int
    minor: int
    root: str
    path: Path
    filesystem: str
    source: str
    options: frozenset[str]


@dataclass(frozen=True)
class Device:
    mount_id: int
    parent_id: int
    major: int
    minor: int
    path: Path
    filesystem: str
    source: str
    disk_sequence: str

    @property
    def id(self) -> str:
        return f"{self.mount_id}:{self.major}:{self.minor}:{self.disk_sequence}"

    @property
    def display_name(self) -> str:
        # Do not place an untrusted filesystem label in markup or a path.
        return f"USB {self.major}:{self.minor}"


@dataclass(frozen=True)
class Entry:
    name: str
    is_directory: bool
    size: int
    mtime_ns: int
    inode: int

    @property
    def display_name(self) -> str:
        return self.name


def _unescape_mount_field(value: str) -> str:
    return re.sub(r"\\(040|011|012|134)", lambda match: _ESCAPES[match[1]], value)


def parse_mountinfo(text: str) -> list[MountRecord]:
    """Parse the kernel's mountinfo format, including its escaped path fields."""
    result = []
    for line in text.splitlines():
        fields = line.split()
        try:
            separator = fields.index("-", 6)
            if separator < 6 or len(fields) != separator + 4:
                continue
            major_text, minor_text = fields[2].split(":")
            if not all(re.fullmatch(r"[0-9]+", item)
                       for item in (fields[0], fields[1], major_text, minor_text)):
                continue
            result.append(MountRecord(
                mount_id=int(fields[0]), parent_id=int(fields[1]),
                major=int(major_text), minor=int(minor_text),
                root=_unescape_mount_field(fields[3]),
                path=Path(_unescape_mount_field(fields[4])),
                filesystem=fields[separator + 1],
                source=_unescape_mount_field(fields[separator + 2]),
                options=frozenset(fields[5].split(",")),
            ))
        except (ValueError, IndexError):
            continue
    return result


def read_mountinfo() -> str:
    with open("/proc/self/mountinfo", "r", encoding="utf-8", errors="surrogateescape") as stream:
        text = stream.read(MAX_MOUNTINFO_BYTES + 1)
    if len(text) > MAX_MOUNTINFO_BYTES:
        raise DeviceUnavailable("Mount information is too large")
    return text


def read_fd_mount_id(fd: int) -> int:
    with open(f"/proc/self/fdinfo/{fd}", "r", encoding="ascii") as stream:
        for line in stream:
            key, separator, value = line.partition(":")
            if key == "mnt_id" and separator:
                return int(value.strip())
    raise DeviceUnavailable("Mount identity is unavailable")


def read_disk_sequence(major: int, minor: int, *, sysfs_root: Path = Path("/sys")) -> str:
    """Find the physical USB disk sequence for a disk or its partition.

    A partition's diskseq file is normally on its parent block device. USB is
    established through the kernel's subsystem links, not a guessed device name.
    The sequence also rejects a replug that reuses a mount ID and device number.
    """
    sys_root = Path(sysfs_root).resolve(strict=True)
    current = (sys_root / "dev/block" / f"{major}:{minor}").resolve(strict=True)
    sequence = None
    is_usb = False
    while current != sys_root and current.is_relative_to(sys_root):
        if sequence is None:
            try:
                candidate = (current / "diskseq").read_text(encoding="ascii").strip()
                if re.fullmatch(r"[0-9]+", candidate):
                    sequence = candidate
            except FileNotFoundError:
                pass
        try:
            subsystem = (current / "subsystem").resolve(strict=True)
            # Kernel guidance identifies a subsystem by its final component;
            # its classification directory may move between bus/class layouts.
            if subsystem.is_relative_to(sys_root) and subsystem.name == "usb":
                is_usb = True
        except FileNotFoundError:
            pass
        current = current.parent
    if sequence is None or not is_usb:
        raise DeviceUnavailable("A physical USB disk identity is unavailable")
    return sequence


def _components(parts: Sequence[str]) -> tuple[str, ...]:
    if isinstance(parts, (str, bytes)):
        raise InvalidSelection("Use relative path components")
    try:
        result = tuple(parts)
    except TypeError:
        raise InvalidSelection("Use relative path components") from None
    for component in result:
        if (not isinstance(component, str) or component in ("", ".", "..")
                or "/" in component or "\0" in component):
            raise InvalidSelection("Invalid relative path")
        try:
            component.encode("utf-8")
        except UnicodeError:
            raise InvalidSelection("Filename is not valid UTF-8") from None
    return result


class USBMounts:
    """Only expose the automounter's current customer USB filesystems.

    The injected readers and root owner make no-mount regression fixtures
    possible. Production callers should use the defaults.
    """

    def __init__(self, root: Path = USB_ROOT, *,
                 mountinfo_reader: Callable[[], str] = read_mountinfo,
                 fd_mount_id_reader: Callable[[int], int] = read_fd_mount_id,
                 disk_sequence_reader: Callable[[int, int], str] = read_disk_sequence,
                 root_owner: int = 0, max_entries: int = MAX_ENTRIES):
        root = Path(root)
        if not root.is_absolute() or ".." in root.parts:
            raise ValueError("USB root must be an absolute fixed path")
        if max_entries < 1:
            raise ValueError("max_entries must be positive")
        self.root = root
        self.mountinfo_reader = mountinfo_reader
        self.fd_mount_id_reader = fd_mount_id_reader
        self.disk_sequence_reader = disk_sequence_reader
        self.root_owner = root_owner
        self.max_entries = max_entries

    def _records(self) -> list[MountRecord]:
        try:
            records = parse_mountinfo(self.mountinfo_reader())
        except (OSError, ValueError, UnicodeError) as error:
            raise DeviceUnavailable("Mount information is unavailable") from error
        return [record for record in records if (
            record.path.parent == self.root
            and record.path.name == f"USB-{record.major}-{record.minor}"
            and record.root == "/"
            and record.filesystem in FILESYSTEMS
            and re.fullmatch(r"/dev/[A-Za-z0-9._-]+", record.source)
            and REQUIRED_OPTIONS.issubset(record.options)
        )]

    def _require_current(self, device: Device) -> None:
        if not isinstance(device, Device):
            raise InvalidSelection("Unknown USB device")
        expected = (device.mount_id, device.parent_id, device.major, device.minor,
                    device.path, device.filesystem, device.source)
        if not any((item.mount_id, item.parent_id, item.major, item.minor,
                    item.path, item.filesystem, item.source) == expected
                   for item in self._records()):
            raise DeviceUnavailable("USB drive was removed or replaced")
        try:
            sequence = self.disk_sequence_reader(device.major, device.minor)
        except (OSError, ValueError) as error:
            raise DeviceUnavailable("USB drive identity is unavailable") from error
        if sequence != device.disk_sequence:
            raise DeviceUnavailable("USB drive was replaced")

    def _open_root(self) -> int:
        descriptor = os.open("/", _DIRECTORY_FLAGS)
        try:
            for component in self.root.parts[1:]:
                child = os.open(component, _DIRECTORY_FLAGS, dir_fd=descriptor)
                os.close(descriptor)
                descriptor = child
            info = os.fstat(descriptor)
            if info.st_uid != self.root_owner or info.st_mode & 0o022:
                raise DeviceUnavailable("USB mount directory is not trusted")
            result, descriptor = descriptor, -1
            return result
        finally:
            if descriptor >= 0:
                os.close(descriptor)

    def _check_fd(self, fd: int, device: Device) -> os.stat_result:
        info = os.fstat(fd)
        if (info.st_dev != os.makedev(device.major, device.minor)
                or self.fd_mount_id_reader(fd) != device.mount_id):
            raise DeviceUnavailable("Path is outside the selected USB mount")
        return info

    @contextmanager
    def _open_mount(self, device: Device) -> Iterator[int]:
        self._require_current(device)
        root_fd = mount_fd = -1
        try:
            root_fd = self._open_root()
            mount_fd = os.open(device.path.name, _DIRECTORY_FLAGS, dir_fd=root_fd)
            info = self._check_fd(mount_fd, device)
            current = os.stat(device.path.name, dir_fd=root_fd, follow_symlinks=False)
            if (info.st_dev, info.st_ino) != (current.st_dev, current.st_ino):
                raise DeviceUnavailable("USB mount changed while opening")
            self._require_current(device)
            yield mount_fd
        except OSError as error:
            raise DeviceUnavailable("USB drive is unavailable") from error
        finally:
            for descriptor in (mount_fd, root_fd):
                if descriptor >= 0:
                    os.close(descriptor)

    @contextmanager
    def _walk(self, mount_fd: int, device: Device, parts: tuple[str, ...],
              *, directory: bool) -> Iterator[int]:
        descriptor = os.dup(mount_fd)
        try:
            for index, name in enumerate(parts):
                final = index == len(parts) - 1
                flags = _DIRECTORY_FLAGS if directory or not final else _PATH_FLAGS
                child = os.open(name, flags, dir_fd=descriptor)
                os.close(descriptor)
                descriptor = child
                info = self._check_fd(descriptor, device)
                if stat.S_ISLNK(info.st_mode):
                    raise InvalidSelection("Symbolic links cannot be selected")
            info = self._check_fd(descriptor, device)
            if directory and not stat.S_ISDIR(info.st_mode):
                raise InvalidSelection("Select a folder")
            if not directory and not stat.S_ISREG(info.st_mode):
                raise InvalidSelection("Select a regular file")
            yield descriptor
        except OSError as error:
            raise InvalidSelection("The selected path is unavailable") from error
        finally:
            os.close(descriptor)

    def devices(self) -> list[Device]:
        devices = []
        try:
            records = self._records()
        except PickerError:
            return []
        for record in records:
            try:
                sequence = self.disk_sequence_reader(record.major, record.minor)
                device = Device(record.mount_id, record.parent_id, record.major,
                                record.minor, record.path, record.filesystem,
                                record.source, sequence)
                with self._open_mount(device):
                    pass
                devices.append(device)
            except (OSError, ValueError, PickerError):
                continue
        return sorted(devices, key=lambda item: (item.major, item.minor, item.mount_id))

    def current(self, device: Device) -> bool:
        try:
            with self._open_mount(device):
                return True
        except PickerError:
            return False

    def list_directory(self, device: Device, relative_parts: Sequence[str] = (),
                       *, show_hidden: bool = False) -> list[Entry]:
        parts = _components(relative_parts)
        entries = []
        with self._open_mount(device) as mount_fd:
            with self._walk(mount_fd, device, parts, directory=True) as directory_fd:
                with os.scandir(directory_fd) as iterator:
                    for count, item in enumerate(iterator, 1):
                        if count > self.max_entries:
                            raise DirectoryTooLarge("This folder contains too many entries")
                        if not show_hidden and item.name.startswith("."):
                            continue
                        try:
                            _components((item.name,))
                            child = os.open(item.name, _PATH_FLAGS, dir_fd=directory_fd)
                        except (OSError, PickerError):
                            continue
                        try:
                            info = self._check_fd(child, device)
                            if stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode):
                                entries.append(Entry(item.name, stat.S_ISDIR(info.st_mode),
                                                     info.st_size, info.st_mtime_ns,
                                                     info.st_ino))
                        except (OSError, PickerError):
                            continue
                        finally:
                            os.close(child)
                self._require_current(device)
                self._check_fd(directory_fd, device)
        return sorted(entries, key=lambda item: (not item.is_directory,
                                                 item.name.casefold(), item.name))

    @contextmanager
    def open_preview(self, device: Device, relative_parts: Sequence[str],
                     expected_entry: Entry, *, max_bytes: int = MAX_PREVIEW_BYTES
                     ) -> Iterator[int]:
        """Lend a read-only descriptor for the listed file while decoding it.

        The caller must not close this descriptor. It can explicitly pass it to
        a child decoder, but must wait for that decoder before leaving the
        context and accept its pixels only after context exit succeeds. The
        decoder still needs its own byte, memory and time limits.

        O_PATH inspection prevents an untrusted FIFO/device from being opened
        for reading. Reopening the held regular-file descriptor through procfs
        then pins that same inode even if its directory entry is replaced.
        No customer-supplied path is ever reopened without the traversal checks.
        """
        parts = _components(relative_parts)
        if (not parts or not isinstance(expected_entry, Entry)
                or expected_entry.is_directory is not False
                or expected_entry.name != parts[-1]):
            raise InvalidSelection("Choose a listed regular file for preview")
        if type(max_bytes) is not int or max_bytes < 1:
            raise ValueError("Preview size limit must be a positive integer")

        def verify_entry(fd: int) -> None:
            info = self._check_fd(fd, device)
            if (not stat.S_ISREG(info.st_mode)
                    or (info.st_ino, info.st_size, info.st_mtime_ns) !=
                    (expected_entry.inode, expected_entry.size, expected_entry.mtime_ns)):
                raise InvalidSelection("The preview file changed")
            if not 0 < info.st_size <= max_bytes:
                raise InvalidSelection("The file size is outside the preview limit")

        with self._open_mount(device) as mount_fd:
            with self._walk(mount_fd, device, parts, directory=False) as path_fd:
                verify_entry(path_fd)
                # This is our held descriptor's kernel procfs link, not a
                # symlink supplied on the drive. O_NOFOLLOW here would reject
                # that link instead of reopening the already-verified inode.
                read_fd = os.open(f"/proc/self/fd/{path_fd}", os.O_RDONLY | os.O_CLOEXEC)
                try:
                    verify_entry(read_fd)
                    with self._walk(mount_fd, device, parts, directory=False) as current_fd:
                        verify_entry(current_fd)
                    self._require_current(device)
                    yield read_fd
                    # The drive or directory entry may have changed while a
                    # slow decoder was running. Never return stale pixels as
                    # a preview of the new file or a replacement drive.
                    self._require_current(device)
                    verify_entry(read_fd)
                    with self._walk(mount_fd, device, parts, directory=False) as current_fd:
                        verify_entry(current_fd)
                    self._require_current(device)
                    self._check_fd(mount_fd, device)
                finally:
                    os.close(read_fd)

    def select(self, device: Device, relative_paths: Sequence[Sequence[str]],
               *, directory: bool = False) -> list[str]:
        if isinstance(relative_paths, (str, bytes)) or not relative_paths:
            raise InvalidSelection("No files were selected")
        if len(relative_paths) > MAX_SELECTION:
            raise InvalidSelection("Too many files were selected")
        paths = list(dict.fromkeys(_components(parts) for parts in relative_paths))
        uris = []
        with self._open_mount(device) as mount_fd:
            for parts in paths:
                with self._walk(mount_fd, device, parts, directory=directory):
                    uris.append(device.path.joinpath(*parts).as_uri())
            self._require_current(device)
            self._check_fd(mount_fd, device)
        return uris
