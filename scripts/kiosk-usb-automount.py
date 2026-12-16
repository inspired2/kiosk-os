#!/usr/bin/env python3
"""Read-only USB media for kiosk uploads; no desktop or D-Bus agent required."""

import json
import logging
import os
from pathlib import Path
import pwd
import re
import signal
import stat
import subprocess
import time

ROOT = Path('/run/media/kiosk')
CONFIG = Path('/etc/kiosk/config')
INSTALLER = Path('/tmp/kiosk-homepage-override')
FILESYSTEMS = {'vfat': 'vfat', 'exfat': 'exfat', 'ntfs': 'ntfs3', 'ntfs3': 'ntfs3'}
# Filename encoding is a mount property, independent of the browser UI locale.
# VFAT's legacy default can turn Cyrillic long names into literal '?'. Its
# dedicated utf8 switch is required; iocharset=utf8 is not recommended for VFAT.
FILENAME_OPTIONS = {'vfat': 'utf8=1', 'exfat': 'iocharset=utf8', 'ntfs3': 'iocharset=utf8'}
RESERVED = {'KIOSK_OS', 'KIOSK_CFG', 'KIOSK_ROOT', 'KIOSK_EFI'}
EFI_GUID = 'c12a7328-f81f-11d2-ba4b-00a0c93ec93b'
INTERVAL = 2
RETRY = 15
STOP = False
LOG = logging.getLogger('kiosk-usb')


def command(*args):
    # lsblk can pass legacy FAT/OEM label bytes through its JSON unchanged.
    # Preserve those bytes without rejecting the entire device scan; labels
    # never determine device paths or mount destinations. Valid UTF-8 remains
    # Unicode regardless of the service's locale. Apply this to stderr too.
    return subprocess.run(args, text=True, encoding='utf-8', errors='surrogateescape',
                          capture_output=True, timeout=12, check=True)


def settings(path=CONFIG):
    result = {}
    for line in path.read_text(encoding='utf-8-sig').splitlines():
        key, sep, value = line.partition('=')
        if sep and not key.lstrip().startswith('#'):
            result[key.strip()] = value.strip()
    return result


def enabled():
    try:
        return settings().get('removable_devices', 'yes') == 'yes' and not INSTALLER.exists()
    except (OSError, UnicodeError):
        return False


def walk(node):
    yield node
    for child in node.get('children') or []:
        yield from walk(child)


def mountpoints(node):
    return [p for p in (node.get('mountpoints') or []) if p]


def owned_path(path):
    return bool(re.fullmatch(r'USB-\d+-\d+', Path(path).name)) and Path(path).parent == ROOT


def protected_disk(disk):
    for node in walk(disk):
        if (str(node.get('label') or '').upper() in RESERVED
                or node.get('fstype') == 'iso9660'
                or str(node.get('parttype') or '').lower() in (EFI_GUID, '0xef')
                or node.get('type') not in ('disk', 'part')
                or any(not owned_path(p) for p in mountpoints(node))):
            return True
    return False


def candidates(disks):
    """Only USB disks, and only supported data partitions (or unpartitioned media)."""
    for disk in disks:
        if disk.get('type') != 'disk' or disk.get('tran') != 'usb' or protected_disk(disk):
            continue
        for node in disk.get('children') or [disk]:
            if (node.get('type') in ('disk', 'part') and node.get('fstype') in FILESYSTEMS
                    and not node.get('children') and re.fullmatch(r'\d+:\d+', node.get('maj:min') or '')
                    and re.fullmatch(r'/dev/[A-Za-z0-9._-]+', node.get('name') or '')):
                yield disk, node


def snapshot():
    return json.loads(command('lsblk', '--json', '--paths', '--tree', '--output',
        'NAME,TYPE,TRAN,FSTYPE,LABEL,PARTTYPE,MAJ:MIN,MOUNTPOINTS').stdout)['blockdevices']


def identity(disk, node):
    """Disk sequence changes when a device number is reused after removal."""
    try:
        sys_disk = Path('/sys/dev/block') / disk['maj:min']
        seq = (sys_disk / 'diskseq').read_text().strip()
        st = os.stat(node['name'])
        if not stat.S_ISBLK(st.st_mode) or f'{os.major(st.st_rdev)}:{os.minor(st.st_rdev)}' != node['maj:min']:
            return None
        return (disk['maj:min'], seq, node['maj:min'], node['name'], node['fstype'])
    except (OSError, KeyError):
        return None


def mounted_paths():
    # Our mount points contain no whitespace or escape sequences.
    return {Path(line.split()[4]) for line in Path('/proc/self/mountinfo').read_text().splitlines()
            if owned_path(line.split()[4])}


def detach(path):
    try:
        if path in mounted_paths():
            # Lazy detach removes the public path even if a browser still holds a file.
            command('umount', '--lazy', '--', str(path))
        path.rmdir()
    except FileNotFoundError:
        pass
    except (OSError, subprocess.SubprocessError) as exc:
        LOG.warning('Cleanup %s: %s', path, exc)


def cleanup():
    for path in mounted_paths():
        detach(path)
    for path in ROOT.iterdir():
        if owned_path(path) and not path.is_symlink():
            detach(path)


def attach(disk, node, token, uid, gid):
    path = ROOT / ('USB-' + node['maj:min'].replace(':', '-'))
    if identity(disk, node) != token or not enabled():
        return None
    # Never follow user-supplied names, labels or symlinks for mount targets.
    if path in mounted_paths():
        return None
    path.mkdir(mode=0o755, exist_ok=True)
    if path.is_symlink() or path.stat().st_uid != 0:
        raise OSError('Unsafe mount directory')
    driver = FILESYSTEMS[node['fstype']]
    options = (f'ro,nodev,nosuid,noexec,uid={uid},gid={gid},fmask=0137,dmask=0027,'
               f'{FILENAME_OPTIONS[driver]}')
    try:
        command('mount', '--internal-only', '-t', driver, '-o',
                options, '--', node['name'], str(path))
        if identity(disk, node) != token or not enabled():
            detach(path)
            return None
        LOG.info('Mounted %s at %s (read-only)', node['name'], path)
        return path
    except (OSError, subprocess.SubprocessError):
        detach(path)
        raise


def stop(*_):
    global STOP
    STOP = True


def main():
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    ROOT.mkdir(mode=0o755, parents=True, exist_ok=True)
    user = pwd.getpwnam('kiosk')
    cleanup()
    active = {}
    failures = {}
    try:
        while not STOP:
            try:
                present = {}
                if enabled():
                    for disk, node in candidates(snapshot()):
                        token = identity(disk, node)
                        if token is not None:
                            present[token] = (disk, node)
                mounted = mounted_paths()
                for token, path in list(active.items()):
                    if token not in present or path not in mounted:
                        detach(path)
                        del active[token]
                # Remove orphaned mounts, including a previous interrupted mount.
                for path in mounted_paths() - set(active.values()):
                    detach(path)
                now = time.monotonic()
                failures = {k: v for k, v in failures.items() if k in present}
                for token, (disk, node) in present.items():
                    if STOP or token in active or failures.get(token, 0) > now:
                        continue
                    try:
                        path = attach(disk, node, token, user.pw_uid, user.pw_gid)
                        if path:
                            active[token] = path
                            failures.pop(token, None)
                    except (OSError, subprocess.SubprocessError) as exc:
                        LOG.warning('Mount failed for %s: %s %s', node['name'], exc,
                                    getattr(exc, 'stderr', '') or '')
                        failures[token] = now + RETRY
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
                LOG.warning('Device scan failed: %s', exc)
            if not STOP:
                time.sleep(INTERVAL)
    finally:
        cleanup()


if __name__ == '__main__':
    main()
