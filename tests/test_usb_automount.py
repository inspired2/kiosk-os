import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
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


class ScanEncoding(unittest.TestCase):
    """Exercise real subprocess decoding before candidate selection."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='kiosk-usb-label-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.binary = self.root / 'bin'
        self.binary.mkdir()
        self.payload = self.root / 'lsblk.json'
        self.diagnostic = self.root / 'lsblk.stderr'
        self.config = self.root / 'kiosk.conf'
        executable = self.binary / 'lsblk'
        executable.write_text(
            f'#!{sys.executable}\n'
            'import os\nfrom pathlib import Path\n'
            f'os.write(1, Path({str(self.payload)!r}).read_bytes())\n'
            f'os.write(2, Path({str(self.diagnostic)!r}).read_bytes())\n',
            encoding='utf-8')
        executable.chmod(0o755)

    def run_scan(self, records, *, ascii_locale=False, raw_label=None,
                 stderr=b'', config=None):
        data = json.dumps({'blockdevices': records}, ensure_ascii=False).encode('utf-8')
        if raw_label is not None:
            data = data.replace(b'RAW_LABEL', raw_label)
        self.payload.write_bytes(data)
        self.diagnostic.write_bytes(stderr)
        if config is not None:
            self.config.write_bytes(config)
        source = str(Path(usb.__file__).resolve())
        code = (
            'import importlib.util,json,locale,sys\nfrom pathlib import Path\n'
            f'spec=importlib.util.spec_from_file_location("usb",{source!r})\n'
            'usb=importlib.util.module_from_spec(spec)\nspec.loader.exec_module(usb)\n'
            'devices=usb.snapshot()\n'
            'result={"selected":[node["name"] for _,node in usb.candidates(devices)],'
            '"labels":[node.get("label") for device in devices for node in usb.walk(device)],'
            '"encoding":locale.getpreferredencoding(False),"utf8_mode":sys.flags.utf8_mode}\n'
            + (f'result["settings"]=usb.settings(Path({str(self.config)!r}))\n'
               if config is not None else '')
            + 'print(json.dumps(result,ensure_ascii=True))\n'
        )
        environment = os.environ | {
            'PATH': str(self.binary) + os.pathsep + os.environ.get('PATH', ''),
            'LANG': 'C' if ascii_locale else 'C.UTF-8',
            'LC_ALL': 'C' if ascii_locale else 'C.UTF-8',
            'PYTHONUTF8': '0' if ascii_locale else '1',
            'PYTHONCOERCECLOCALE': '0',
        }
        result = subprocess.run([sys.executable, '-c', code], env=environment,
                                capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr.decode('utf-8', 'replace'))
        decoded = json.loads(result.stdout)
        if ascii_locale:
            self.assertEqual(decoded['utf8_mode'], 0)
            self.assertNotEqual(decoded['encoding'].lower().replace('-', ''), 'utf8')
        return decoded

    def test_utf8_labels_survive_ascii_and_utf8_process_locales(self):
        for ascii_locale in (True, False):
            with self.subTest(ascii_locale=ascii_locale):
                result = self.run_scan([disk(partition(label='ФОТО СЕМЬИ 2026'))],
                                       ascii_locale=ascii_locale)
                self.assertEqual(result['selected'], ['/dev/sdb1'])
                self.assertIn('ФОТО СЕМЬИ 2026', result['labels'])

    def test_legacy_fat_labels_do_not_block_other_drives(self):
        records = [disk(partition(label='PHOTOS')),
                   disk(partition(name='/dev/sdc1', label='RAW_LABEL', **{'maj:min': '8:33'}),
                        name='/dev/sdc', **{'maj:min': '8:32'})]
        for encoding in ('cp866', 'cp1251'):
            label = 'ФОТО'.encode(encoding)
            for ascii_locale in (True, False):
                with self.subTest(encoding=encoding, ascii_locale=ascii_locale):
                    result = self.run_scan(records, ascii_locale=ascii_locale, raw_label=label)
                    self.assertEqual(result['selected'], ['/dev/sdb1', '/dev/sdc1'])
                    self.assertEqual(result['labels'][-1].encode('utf-8', 'surrogateescape'), label)

    def test_reserved_and_unsafe_records_remain_excluded(self):
        records = [disk(partition(label='RAW_LABEL')),
                   disk(partition(label='kiosk_cfg', name='/dev/sdc1'), name='/dev/sdc'),
                   disk(partition(label='ФОТО', name='/dev/../etc/passwd')),
                   disk(partition(label='ФОТО', mountpoints=['/home/kiosk/ФОТО'])),
                   disk(partition(label='ФОТО'), tran='sata')]
        for ascii_locale in (True, False):
            with self.subTest(ascii_locale=ascii_locale):
                result = self.run_scan(records, ascii_locale=ascii_locale,
                                       raw_label='ФОТО'.encode('cp866'))
                self.assertEqual(result['selected'], ['/dev/sdb1'])

    def test_non_utf8_diagnostic_does_not_break_successful_scan(self):
        for ascii_locale in (True, False):
            with self.subTest(ascii_locale=ascii_locale):
                result = self.run_scan([disk(partition(label='PHOTOS'))],
                                       ascii_locale=ascii_locale,
                                       stderr='Предупреждение'.encode('cp866'))
                self.assertEqual(result['selected'], ['/dev/sdb1'])

    def test_utf8_configuration_comments_work_with_ascii_process_locale(self):
        result = self.run_scan([], ascii_locale=True,
                               config='# Фотографии клиентов\nremovable_devices=yes\n'.encode('utf-8'))
        self.assertEqual(result['settings']['removable_devices'], 'yes')

    def test_utf8_bom_does_not_hide_disabled_usb_setting(self):
        result = self.run_scan([], config='\ufeffremovable_devices=no\n'.encode('utf-8'))
        self.assertEqual(result['settings'].get('removable_devices'), 'no')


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
