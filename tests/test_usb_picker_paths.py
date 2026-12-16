"""Exercise the chooser boundary without mounting anything or opening a GUI.

Temporary directories supply actual fd-relative file operations. Only kernel
mount metadata and USB identities are synthetic; no test needs root privileges.
"""

from dataclasses import replace
import fcntl
import importlib.util
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest import mock
from urllib.parse import unquote, urlsplit


spec = importlib.util.spec_from_file_location(
    'kiosk_usb_picker', Path(__file__).resolve().parents[1] / 'scripts/kiosk_usb_picker.py')
picker = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = picker
spec.loader.exec_module(picker)


def escaped(value):
    return (str(value).replace('\\', '\\134').replace(' ', '\\040')
            .replace('\t', '\\011').replace('\n', '\\012'))


class MountParser(unittest.TestCase):
    def test_escaped_fields_and_optional_fields(self):
        text = ('17 1 8:33 / /run/media/a\\040b\\011c\\134d ro,nodev,nosuid,noexec '
                'shared:4 master:5 - vfat /dev/sdc1 ro,utf8=1\n')
        record, = picker.parse_mountinfo(text)
        self.assertEqual(record.mount_id, 17)
        self.assertEqual(record.path, Path('/run/media/a b\tc\\d'))
        self.assertEqual(record.options, picker.REQUIRED_OPTIONS)
        self.assertEqual(record.filesystem, 'vfat')

    def test_malformed_records_are_not_devices(self):
        invalid = ('', '1 2 3', 'x 2 8:17 / /usb ro - vfat /dev/sdb1 ro',
                   '1 2 8:17:2 / /usb ro - vfat /dev/sdb1 ro',
                   '1 2 8:17 / /usb ro - vfat /dev/sdb1',
                   '1 2 8:17 / /usb ro - vfat /dev/sdb1 ro extra',
                   '1 2 -8:17 / /usb ro - vfat /dev/sdb1 ro')
        self.assertEqual(picker.parse_mountinfo('\n'.join(invalid)), [])


class USBIdentity(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'sys'
        (self.root / 'dev/block').mkdir(parents=True)
        (self.root / 'bus/usb').mkdir(parents=True)
        self.usb = self.root / 'devices/pci/usb1/1-2'
        self.disk = self.usb / 'host0/target0/block/sdb'
        self.partition = self.disk / 'sdb1'
        self.partition.mkdir(parents=True)
        (self.usb / 'subsystem').symlink_to(self.root / 'bus/usb')
        (self.disk / 'diskseq').write_text('52\n', encoding='ascii')
        (self.root / 'dev/block/8:16').symlink_to(self.disk)
        (self.root / 'dev/block/8:17').symlink_to(self.partition)

    def test_whole_disk_and_partition_have_same_generation(self):
        for minor in (16, 17):
            self.assertEqual(picker.read_disk_sequence(8, minor, sysfs_root=self.root), '52')

    def test_non_usb_disks_and_missing_sequence_fail_closed(self):
        (self.usb / 'subsystem').unlink()
        with self.assertRaises(picker.DeviceUnavailable):
            picker.read_disk_sequence(8, 17, sysfs_root=self.root)
        (self.usb / 'subsystem').symlink_to(self.root / 'bus/usb')
        (self.disk / 'diskseq').unlink()
        with self.assertRaises(picker.DeviceUnavailable):
            picker.read_disk_sequence(8, 17, sysfs_root=self.root)


class FilesystemBoundary(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / 'customer USB'
        self.root.mkdir(mode=0o755)
        self.major = os.major(self.root.stat().st_dev)
        self.minor = os.minor(self.root.stat().st_dev)
        self.drive = self.root / f'USB-{self.major}-{self.minor}'
        self.drive.mkdir()
        self.sequence = '41'
        self.mount_id = 100
        self.table = self.record()
        self.foreign_paths = set()
        self.model = picker.USBMounts(
            self.root, mountinfo_reader=lambda: self.table,
            fd_mount_id_reader=self.fd_mount_id,
            disk_sequence_reader=lambda major, minor: self.sequence,
            root_owner=os.getuid())
        self.device, = self.model.devices()

    def record(self, **overrides):
        values = dict(mount_id=self.mount_id, parent_id=1, major=self.major,
                      minor=self.minor, root='/', path=self.drive, filesystem='vfat',
                      source='/dev/sdb1', options='ro,nodev,nosuid,noexec')
        values.update(overrides)
        return ('{mount_id} {parent_id} {major}:{minor} {root} {path} {options} '
                '- {filesystem} {source} ro\n').format(
                    **{**values, 'path': escaped(values['path'])})

    def fd_mount_id(self, fd):
        # A synthetic nested mount can have the same st_dev as its parent.
        path = Path(os.readlink(f'/proc/self/fd/{fd}'))
        if any(path == foreign or foreign in path.parents for foreign in self.foreign_paths):
            return self.mount_id + 1
        return self.mount_id

    def test_virtual_root_contains_only_valid_usb_mounts(self):
        self.assertEqual([device.path for device in self.model.devices()], [self.drive])
        self.assertEqual(self.device.display_name, f'USB {self.major}:{self.minor}')
        self.assertNotIn('/home', self.device.display_name)
        (self.root / 'USB-8-99').mkdir()
        self.assertEqual(len(self.model.devices()), 1)
        self.table = ''
        self.assertEqual(self.model.devices(), [])

    def test_untrusted_filesystems_paths_sources_and_flags_are_ignored(self):
        variants = [dict(filesystem='ext4'), dict(filesystem='fuseblk'),
                    dict(root='/subfolder'), dict(path=self.root / 'USB-8-999'),
                    dict(path=self.base / self.drive.name), dict(source='none'),
                    dict(source='/dev/../etc/passwd')]
        variants += [dict(options=','.join(sorted(picker.REQUIRED_OPTIONS - {flag})))
                     for flag in picker.REQUIRED_OPTIONS]
        for values in variants:
            with self.subTest(values=values):
                self.table = self.record(**values)
                self.assertEqual(self.model.devices(), [])
        for filesystem in ('vfat', 'exfat', 'ntfs3'):
            with self.subTest(filesystem=filesystem):
                self.table = self.record(filesystem=filesystem)
                self.assertEqual(len(self.model.devices()), 1)

    def test_mount_identity_matches_open_descriptor(self):
        # The mount table alone must not authorize an ordinary directory.
        self.model.fd_mount_id_reader = lambda fd: 999
        self.assertEqual(self.model.devices(), [])
        self.assertFalse(self.model.current(self.device))

    def test_mount_device_number_matches_open_descriptor(self):
        wrong_minor = self.minor + 1
        wrong_path = self.root / f'USB-{self.major}-{wrong_minor}'
        wrong_path.mkdir()
        self.table = self.record(minor=wrong_minor, path=wrong_path)
        self.assertEqual(self.model.devices(), [])

    def test_only_topmost_stacked_mount_is_exposed(self):
        self.table = self.record(mount_id=99) + self.record()
        devices = self.model.devices()
        self.assertEqual([device.mount_id for device in devices], [100])

    def test_removal_and_remount_invalidate_existing_device(self):
        self.table = ''
        self.assertFalse(self.model.current(self.device))
        with self.assertRaises(picker.DeviceUnavailable):
            self.model.list_directory(self.device)
        self.mount_id += 1
        self.table = self.record()
        self.assertFalse(self.model.current(self.device))
        new_device, = self.model.devices()
        self.assertNotEqual(self.device.id, new_device.id)

    def test_reused_mount_id_and_device_number_need_same_disk_sequence(self):
        self.sequence = '42'
        self.assertFalse(self.model.current(self.device))
        replacement, = self.model.devices()
        self.assertNotEqual(self.device.id, replacement.id)

    def test_root_directory_must_be_owned_and_nonwritable(self):
        self.root.chmod(0o777)
        self.assertEqual(self.model.devices(), [])
        self.root.chmod(0o755)
        self.model.root_owner = os.getuid() + 1
        self.assertEqual(self.model.devices(), [])

    def test_symlink_in_root_path_is_rejected(self):
        alias = self.base / 'alias'
        alias.symlink_to(self.root, target_is_directory=True)
        self.model.root = alias
        self.table = self.record(path=alias / self.drive.name)
        self.assertEqual(self.model.devices(), [])

    def test_listing_and_selection_preserve_cyrillic_names(self):
        (self.drive / 'Фотографии').mkdir()
        (self.drive / 'снимок №1.jpg').write_bytes(b'photo')
        (self.drive / '.hidden').write_bytes(b'x')
        entries = self.model.list_directory(self.device)
        self.assertEqual([entry.name for entry in entries], ['Фотографии', 'снимок №1.jpg'])
        self.assertTrue(entries[0].is_directory)
        self.assertEqual(entries[1].size, 5)
        self.assertEqual(entries[1].display_name, 'снимок №1.jpg')
        self.assertEqual(len(self.model.list_directory(self.device, show_hidden=True)), 3)
        uri, = self.model.select(self.device, [('снимок №1.jpg',)])
        self.assertEqual(urlsplit(uri).scheme, 'file')
        self.assertEqual(unquote(urlsplit(uri).path), str(self.drive / 'снимок №1.jpg'))

    def test_deep_relative_traversal_and_selection_deduplication(self):
        folder = self.drive / 'Папка' / 'Вложенная папка'
        folder.mkdir(parents=True)
        (folder / '1.png').write_bytes(b'x')
        parts = ('Папка', 'Вложенная папка')
        self.assertEqual([entry.name for entry in self.model.list_directory(self.device, parts)], ['1.png'])
        self.assertEqual(self.model.select(self.device, [parts + ('1.png',)] * 2),
                         [(folder / '1.png').as_uri()])

    def test_escape_and_invalid_components_are_rejected(self):
        invalid = [('..',), ('.',), ('',), ('/etc/passwd',), ('a/b',),
                   ('x\0y',), ('\udcff',), (b'raw',), 'text', None]
        for parts in invalid:
            with self.subTest(parts=parts):
                with self.assertRaises(picker.InvalidSelection):
                    self.model.list_directory(self.device, parts)
                with self.assertRaises(picker.InvalidSelection):
                    self.model.select(self.device, [parts])

    def test_backslash_is_an_ordinary_filename_not_a_separator(self):
        name = 'folder\\picture.jpg'
        (self.drive / name).write_bytes(b'x')
        self.assertEqual(self.model.select(self.device, [(name,)]), [(self.drive / name).as_uri()])

    def test_symlinks_are_never_listed_or_followed(self):
        (self.drive / 'real.jpg').write_bytes(b'photo')
        (self.drive / 'within').symlink_to('real.jpg')
        (self.drive / 'outside').symlink_to(self.base)
        (self.drive / 'broken').symlink_to('missing')
        self.assertEqual([entry.name for entry in self.model.list_directory(self.device)], ['real.jpg'])
        for parts in (('within',), ('outside', 'secret'), ('broken',)):
            with self.subTest(parts=parts), self.assertRaises(picker.InvalidSelection):
                self.model.select(self.device, [parts])

    def test_special_files_are_ignored_and_cannot_block_selection(self):
        os.mkfifo(self.drive / 'pipe')
        self.assertEqual(self.model.list_directory(self.device), [])
        with self.assertRaises(picker.InvalidSelection):
            self.model.select(self.device, [('pipe',)])

    def test_foreign_nested_mount_even_on_same_device_is_excluded(self):
        nested = self.drive / 'nested'
        nested.mkdir()
        (nested / 'secret').write_bytes(b'x')
        self.foreign_paths.add(nested)
        self.assertEqual(self.model.list_directory(self.device), [])
        with self.assertRaises(picker.DeviceUnavailable):
            self.model.list_directory(self.device, ('nested',))
        with self.assertRaises(picker.DeviceUnavailable):
            self.model.select(self.device, [('nested', 'secret')])

    def test_file_and_directory_modes_do_not_mix(self):
        (self.drive / 'folder').mkdir()
        (self.drive / 'photo.jpg').write_bytes(b'x')
        self.assertEqual(self.model.select(self.device, [()], directory=True), [self.drive.as_uri()])
        self.assertEqual(self.model.select(self.device, [('folder',)], directory=True),
                         [(self.drive / 'folder').as_uri()])
        for paths, directory in (([()], False), ([('folder',)], False), ([('photo.jpg',)], True)):
            with self.subTest(paths=paths, directory=directory), self.assertRaises(picker.InvalidSelection):
                self.model.select(self.device, paths, directory=directory)
        with self.assertRaises(picker.InvalidSelection):
            self.model.select(self.device, [('photo.jpg',), ('missing',)])

    def test_empty_and_oversized_selections_are_rejected(self):
        for paths in ([], 'photo.jpg', [('x',)] * (picker.MAX_SELECTION + 1)):
            with self.assertRaises(picker.InvalidSelection):
                self.model.select(self.device, paths)

    def test_drive_removed_during_listing_cannot_return_stale_entries(self):
        (self.drive / 'photo.jpg').write_bytes(b'x')
        original_reader = self.model.fd_mount_id_reader

        def detach_on_child(fd):
            if Path(os.readlink(f'/proc/self/fd/{fd}')).name == 'photo.jpg':
                self.table = ''
            return original_reader(fd)

        self.model.fd_mount_id_reader = detach_on_child
        with self.assertRaises(picker.DeviceUnavailable):
            self.model.list_directory(self.device)

    def test_drive_replaced_during_selection_returns_no_uris(self):
        (self.drive / 'photo.jpg').write_bytes(b'x')
        original_reader = self.model.fd_mount_id_reader

        def replace_on_file(fd):
            if Path(os.readlink(f'/proc/self/fd/{fd}')).name == 'photo.jpg':
                self.sequence = '42'
            return original_reader(fd)

        self.model.fd_mount_id_reader = replace_on_file
        with self.assertRaises(picker.DeviceUnavailable):
            self.model.select(self.device, [('photo.jpg',)])

    def test_directory_size_is_bounded(self):
        for name in ('1', '2', '3'):
            (self.drive / name).write_bytes(b'x')
        self.model.max_entries = 2
        with self.assertRaises(picker.DirectoryTooLarge):
            self.model.list_directory(self.device)

    @staticmethod
    def preview_entry(path):
        info = path.stat(follow_symlinks=False)
        return picker.Entry(path.name, stat.S_ISDIR(info.st_mode), info.st_size,
                            info.st_mtime_ns, info.st_ino)

    def test_preview_reads_unicode_file_through_readonly_descriptor(self):
        folder = self.drive / 'Фотографии'
        folder.mkdir()
        photo = folder / 'Семья №1.jpg'
        content = b'preview input bytes'
        photo.write_bytes(content)
        entry, = self.model.list_directory(self.device, ('Фотографии',))
        with self.model.open_preview(self.device, ('Фотографии', photo.name), entry) as fd:
            self.assertEqual(os.read(fd, len(content) + 1), content)
            self.assertEqual(fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE, os.O_RDONLY)
            self.assertFalse(os.get_inheritable(fd))
            with self.assertRaises(OSError):
                os.write(fd, b'cannot modify customer media')
        with self.assertRaises(OSError):
            os.fstat(fd)
        self.assertEqual(photo.read_bytes(), content)

    def test_preview_requires_the_exact_listed_regular_file(self):
        photo = self.drive / 'photo.jpg'
        photo.write_bytes(b'photo')
        entry = self.preview_entry(photo)
        invalid = (None, 'photo.jpg', replace(entry, name='another.jpg'),
                   replace(entry, is_directory=True), replace(entry, inode=entry.inode + 1),
                   replace(entry, size=entry.size + 1), replace(entry, mtime_ns=entry.mtime_ns + 1))
        for expected in invalid:
            with self.subTest(expected=expected), self.assertRaises(picker.InvalidSelection):
                with self.model.open_preview(self.device, (photo.name,), expected):
                    self.fail('An unlisted or changed file was opened for preview')

    def test_preview_rejects_empty_and_oversized_files_before_read_open(self):
        photo = self.drive / 'photo.jpg'
        real_open = os.open
        for size in (0, picker.MAX_PREVIEW_BYTES + 1):
            with self.subTest(size=size):
                with photo.open('wb') as stream:
                    stream.truncate(size)
                entry = self.preview_entry(photo)
                with mock.patch.object(picker.os, 'open', wraps=real_open) as calls:
                    with self.assertRaises(picker.InvalidSelection):
                        with self.model.open_preview(self.device, (photo.name,), entry):
                            self.fail('Size-limited file reached a decoder')
                    self.assertFalse(any(str(call.args[0]).startswith('/proc/self/fd/')
                                         for call in calls.call_args_list))
        photo.write_bytes(b'12345678')
        entry = self.preview_entry(photo)
        with self.model.open_preview(self.device, (photo.name,), entry, max_bytes=8) as fd:
            self.assertEqual(os.read(fd, 9), b'12345678')
        with self.assertRaises(picker.InvalidSelection):
            with self.model.open_preview(self.device, (photo.name,), entry, max_bytes=7):
                self.fail('Custom preview size limit was ignored')

    def test_preview_does_not_follow_links_or_read_special_files(self):
        outside = self.base / 'outside.jpg'
        outside.write_bytes(b'outside the USB mount')
        (self.drive / 'link.jpg').symlink_to(outside)
        (self.drive / 'outside').symlink_to(self.base, target_is_directory=True)
        (self.drive / 'folder').mkdir()
        os.mkfifo(self.drive / 'pipe')
        real_open = os.open

        def guarded_open(path, flags, *args, **kwargs):
            # A broken implementation must fail this test rather than block
            # opening a FIFO or follow the outside target for an actual read.
            self.assertFalse(str(path).startswith('/proc/self/fd/'))
            if str(path) in ('pipe', 'link.jpg'):
                self.assertTrue(flags & os.O_PATH)
            return real_open(path, flags, *args, **kwargs)

        for parts in (('link.jpg',), ('outside', 'outside.jpg'), ('folder',), ('pipe',)):
            fake = picker.Entry(parts[-1], False, 1, 1, 1)
            with self.subTest(parts=parts), mock.patch.object(picker.os, 'open', guarded_open):
                with self.assertRaises(picker.InvalidSelection):
                    with self.model.open_preview(self.device, parts, fake):
                        self.fail('A link, directory or special file reached a decoder')

    def test_preview_rejects_absolute_traversal_and_invalid_paths(self):
        entry = picker.Entry('photo.jpg', False, 1, 1, 1)
        for parts in ((), ('..', 'photo.jpg'), ('/photo.jpg',), ('.',), ('',),
                      ('folder/photo.jpg',), ('x\0y',), ('\udcff',), (b'raw',), 'text', None):
            with self.subTest(parts=parts), self.assertRaises(picker.InvalidSelection):
                with self.model.open_preview(self.device, parts, entry):
                    self.fail('Invalid path was opened for preview')

    def test_preview_rejects_a_foreign_mount_with_the_same_device_number(self):
        nested = self.drive / 'nested'
        nested.mkdir()
        photo = nested / 'photo.jpg'
        photo.write_bytes(b'photo')
        entry = self.preview_entry(photo)
        self.foreign_paths.add(nested)
        with self.assertRaises(picker.DeviceUnavailable):
            with self.model.open_preview(self.device, ('nested', photo.name), entry):
                self.fail('A foreign nested mount reached a decoder')

    def test_preview_rechecks_mount_identity_of_the_readable_descriptor(self):
        photo = self.drive / 'photo.jpg'
        photo.write_bytes(b'photo')
        entry = self.preview_entry(photo)
        original_reader = self.model.fd_mount_id_reader

        def different_read_mount(fd):
            flags = fcntl.fcntl(fd, fcntl.F_GETFL)
            if Path(os.readlink(f'/proc/self/fd/{fd}')) == photo and not flags & os.O_PATH:
                return self.mount_id + 1
            return original_reader(fd)

        self.model.fd_mount_id_reader = different_read_mount
        with self.assertRaises(picker.DeviceUnavailable):
            with self.model.open_preview(self.device, (photo.name,), entry):
                self.fail('A descriptor with a different mount ID was accepted')

    def test_preview_rejects_drive_removal_or_replacement_during_decode(self):
        photo = self.drive / 'photo.jpg'
        photo.write_bytes(b'photo')
        entry = self.preview_entry(photo)
        for change in ('removed', 'mount-id', 'disk-sequence'):
            with self.subTest(change=change):
                self.mount_id = 100
                self.sequence = '41'
                self.table = self.record()
                with self.assertRaises(picker.DeviceUnavailable):
                    with self.model.open_preview(self.device, (photo.name,), entry) as fd:
                        self.assertEqual(os.read(fd, 5), b'photo')
                        if change == 'removed':
                            self.table = ''
                        elif change == 'mount-id':
                            self.mount_id += 1
                            self.table = self.record()
                        else:
                            self.sequence = '42'
                with self.assertRaises(OSError):
                    os.fstat(fd)

    def test_preview_rejects_file_size_or_time_change_during_decode(self):
        photo = self.drive / 'photo.jpg'
        for change in ('size', 'mtime'):
            with self.subTest(change=change):
                photo.write_bytes(b'photo')
                entry = self.preview_entry(photo)
                with self.assertRaises(picker.InvalidSelection):
                    with self.model.open_preview(self.device, (photo.name,), entry) as fd:
                        self.assertEqual(os.read(fd, 5), b'photo')
                        if change == 'size':
                            photo.write_bytes(b'a larger replacement')
                        else:
                            os.utime(photo, ns=(entry.mtime_ns, entry.mtime_ns + 1000000))
                with self.assertRaises(OSError):
                    os.fstat(fd)

    def test_preview_rejects_replaced_path_even_when_size_and_time_match(self):
        photo = self.drive / 'photo.jpg'
        photo.write_bytes(b'old image')
        entry = self.preview_entry(photo)
        replacement = self.drive / 'replacement.jpg'
        replacement.write_bytes(b'new image')
        os.utime(replacement, ns=(entry.mtime_ns, entry.mtime_ns))
        with self.assertRaises(picker.InvalidSelection):
            with self.model.open_preview(self.device, (photo.name,), entry) as fd:
                os.replace(replacement, photo)
                self.assertEqual(os.read(fd, entry.size), b'old image')
        with self.assertRaises(OSError):
            os.fstat(fd)

    def test_preview_reopen_race_cannot_redirect_the_read_to_a_symlink(self):
        photo = self.drive / 'photo.jpg'
        photo.write_bytes(b'USB photo')
        entry = self.preview_entry(photo)
        outside = self.base / 'outside.jpg'
        outside.write_bytes(b'outside content')
        real_open = os.open
        inspected = []

        def replace_before_read_open(path, flags, *args, **kwargs):
            if str(path).startswith('/proc/self/fd/'):
                photo.unlink()
                photo.symlink_to(outside)
                descriptor = real_open(path, flags, *args, **kwargs)
                inspected.append((descriptor, os.read(descriptor, 100)))
                os.lseek(descriptor, 0, os.SEEK_SET)
                return descriptor
            return real_open(path, flags, *args, **kwargs)

        with mock.patch.object(picker.os, 'open', replace_before_read_open):
            with self.assertRaises(picker.InvalidSelection):
                with self.model.open_preview(self.device, (photo.name,), entry):
                    self.fail('A replaced pathname was accepted for preview')
        self.assertEqual([content for _, content in inspected], [b'USB photo'])
        for fd, _ in inspected:
            with self.assertRaises(OSError):
                os.fstat(fd)

    def test_preview_closes_descriptors_after_decoder_or_read_open_failure(self):
        photo = self.drive / 'photo.jpg'
        photo.write_bytes(b'photo')
        entry = self.preview_entry(photo)
        real_open, real_dup = os.open, os.dup
        for failure in ('decoder', 'open'):
            opened = []

            def tracked_open(path, flags, *args, **kwargs):
                if failure == 'open' and str(path).startswith('/proc/self/fd/'):
                    raise PermissionError('synthetic read denial')
                fd = real_open(path, flags, *args, **kwargs)
                opened.append(fd)
                return fd

            def tracked_dup(fd):
                result = real_dup(fd)
                opened.append(result)
                return result

            exception = RuntimeError if failure == 'decoder' else picker.InvalidSelection
            with self.subTest(failure=failure), mock.patch.object(picker.os, 'open', tracked_open), \
                    mock.patch.object(picker.os, 'dup', tracked_dup):
                with self.assertRaises(exception):
                    with self.model.open_preview(self.device, (photo.name,), entry):
                        raise RuntimeError('synthetic decoder failure')
            self.assertTrue(opened)
            for fd in opened:
                with self.assertRaises(OSError):
                    os.fstat(fd)

    def test_preview_size_limit_requires_a_positive_integer(self):
        photo = self.drive / 'photo.jpg'
        photo.write_bytes(b'photo')
        entry = self.preview_entry(photo)
        for limit in (0, -1, True, None, 1.5):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                with self.model.open_preview(self.device, (photo.name,), entry, max_bytes=limit):
                    self.fail('Invalid preview limit was accepted')


if __name__ == '__main__':
    unittest.main()
