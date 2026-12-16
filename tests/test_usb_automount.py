import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('usb', Path(__file__).resolve().parents[1] / 'scripts/kiosk-usb-automount.py')
usb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(usb)


def partition(n=1, **overrides):
    return dict({'name': f'/dev/sdb{n}', 'type': 'part', 'fstype': 'vfat',
                 'maj:min': f'8:{16+n}', 'mountpoints': [None]}, **overrides)


def disk(*parts, **overrides):
    return dict({'name': '/dev/sdb', 'type': 'disk', 'tran': 'usb',
                 'maj:min': '8:16', 'children': list(parts), 'mountpoints': [None]}, **overrides)


class Selection(unittest.TestCase):
    def test_multiple_partitions_and_filesystems(self):
        d = disk(partition(), partition(2, fstype='exfat'), partition(3, fstype='ntfs'))
        self.assertEqual(len(list(usb.candidates([d]))), 3)

    def test_unpartitioned_usb(self):
        d = disk(fstype='exfat')
        self.assertEqual(list(usb.candidates([d])), [(d, d)])

    def test_internal_storage_ignored(self):
        self.assertFalse(list(usb.candidates([disk(partition(), tran='sata')])))

    def test_reserved_partitions_protect_whole_disk(self):
        for label in usb.RESERVED:
            with self.subTest(label=label):
                self.assertFalse(list(usb.candidates([disk(partition(label=label), partition(2))])))

    def test_iso_efi_and_mounted_system_excluded(self):
        for p in (partition(fstype='iso9660'), partition(parttype=usb.EFI_GUID),
                  partition(mountpoints=['/iso']), partition(mountpoints=['/boot'])):
            self.assertFalse(list(usb.candidates([disk(p, partition(2))])))

    def test_own_mount_not_excluded(self):
        self.assertEqual(len(list(usb.candidates([disk(partition(mountpoints=['/run/media/kiosk/USB-8-17']))]))), 1)

    def test_unsupported_and_invalid_names(self):
        for p in (partition(fstype='ext4'), partition(fstype='crypto_LUKS'),
                  partition(name='/dev/../../etc/passwd'), partition(**{'maj:min': 'bad'})):
            self.assertFalse(list(usb.candidates([disk(p)])))

    def test_mapped_device_protects_disk(self):
        p = partition(children=[{'type': 'crypt'}])
        self.assertFalse(list(usb.candidates([disk(p, partition(2))])))

    def test_mount_paths(self):
        self.assertTrue(usb.owned_path('/run/media/kiosk/USB-8-17'))
        for p in ('/run/media/kiosk/USB-abc', '/run/media/USB-8-17', '/home/kiosk/USB-8-17'):
            self.assertFalse(usb.owned_path(p))


class Settings(unittest.TestCase):
    def test_config_parser(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / 'config'
            f.write_text('# removable_devices=yes\nremovable_devices=yes\n removable_devices = no \n')
            self.assertEqual(usb.settings(f)['removable_devices'], 'no')

    def test_disabled_and_installer(self):
        with patch.object(usb, 'settings', return_value={'removable_devices': 'no'}):
            self.assertFalse(usb.enabled())
        with patch.object(usb, 'settings', return_value={'removable_devices': 'yes'}), patch.object(usb, 'INSTALLER') as marker:
            marker.exists.return_value = True
            self.assertFalse(usb.enabled())
            marker.exists.return_value = False
            self.assertTrue(usb.enabled())
        with patch.object(usb, 'settings', side_effect=FileNotFoundError):
            self.assertFalse(usb.enabled())


class Mount(unittest.TestCase):
    def test_mount_options_and_driver(self):
        # Exercise the actual attach path: all supported media must expose
        # Unicode names in UTF-8 while retaining the read-only permission policy.
        for fstype, driver, encoding in (
                ('vfat', 'vfat', 'utf8=1'),
                ('exfat', 'exfat', 'iocharset=utf8'),
                ('ntfs', 'ntfs3', 'iocharset=utf8'),
                ('ntfs3', 'ntfs3', 'iocharset=utf8')):
            for locale in ('C', 'en_US.UTF-8', 'ru_RU.UTF-8'):
                with self.subTest(fstype=fstype, locale=locale), \
                     patch.dict(os.environ, {'LANG': locale, 'LC_ALL': locale}), \
                     tempfile.TemporaryDirectory() as tmp, patch.object(usb, 'ROOT', Path(tmp)), \
                     patch.object(usb, 'identity', return_value='token'), patch.object(usb, 'enabled', return_value=True), \
                     patch.object(usb, 'mounted_paths', return_value=set()), patch.object(usb, 'command') as cmd, \
                     patch.object(Path, 'stat', wraps=None) as st:
                    # The mount directory ownership guard expects root; mock stat only here.
                    st.return_value.st_uid = 0
                    st.return_value.st_mode = 0o40755
                    p = partition(fstype=fstype)
                    result = usb.attach(disk(p), p, 'token', 1000, 100)
                    self.assertEqual(result, Path(tmp) / 'USB-8-17')
                    cmd.assert_called_once()
                    args = cmd.call_args.args
                    self.assertEqual(args[:5], ('mount', '--internal-only', '-t', driver, '-o'))
                    options = set(args[5].split(','))
                    self.assertEqual(options, {
                        'ro', 'nodev', 'nosuid', 'noexec', 'uid=1000', 'gid=100',
                        'fmask=0137', 'dmask=0027', encoding,
                    })
                    self.assertEqual(args[-3:], ('--', '/dev/sdb1', str(result)))

    def test_device_changed_before_mount(self):
        p = partition(); d = disk(p)
        with patch.object(usb, 'identity', return_value='new-token'), patch.object(usb, 'command') as cmd:
            self.assertIsNone(usb.attach(d, p, 'old-token', 1000, 100))
            cmd.assert_not_called()


if __name__ == '__main__':
    unittest.main()
