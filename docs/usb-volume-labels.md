# Cyrillic USB volume labels

This fix is included in `main` and `feat/usb-only-picker`. It addresses a drive
that fails to automount with a Cyrillic volume label but mounts when the same label is changed
to Latin letters. No label change, formatting or new kiosk.conf option is
required after installing the updated image.

## Cause

The automounter reads `lsblk --json` output before deciding which USB partitions
to mount. Python previously decoded that output using its process locale and
strict error handling. A non-ASCII label could therefore fail decoding under
an ASCII process locale. Legacy FAT labels can also contain OEM/codepage bytes
that are not UTF-8, causing the same failure even in a UTF-8 environment.

The pinned util-linux 2.39.4 reads FAT's short volume-label bytes and can pass
non-UTF-8 bytes through its JSON writer. A failed text decode rejects the whole
scan before mount selection, so one such label can also delay mounting another
otherwise eligible drive. This is separate from the earlier mount options
that corrected Cyrillic file and folder names after mounting.

## Change

The command wrapper now explicitly decodes as UTF-8 using `surrogateescape`:
valid UTF-8 stays Unicode, while undecodable metadata bytes are preserved
without aborting the scan. The same handling applies to command diagnostics.
It does not guess whether a label uses CP866, CP1251 or another legacy encoding.

Labels are used only to exclude reserved `KIOSK_*` media. They do not determine
the mount source or destination. Mounts still use a verified device path and
the stable `/run/media/kiosk/USB-MAJOR-MINOR` directory. The USB-only picker
continues to show stable USB identifiers rather than the volume label.

The automounter also reads its configuration explicitly as UTF-8, accepting an
optional UTF-8 BOM. Cyrillic comments no longer depend on the daemon locale,
and a BOM before `removable_devices=no` cannot hide that setting.

The existing read-only flags, driver-specific filename options, supported
filesystems, boot/internal-disk exclusions and device-generation checks remain
in use. The program does not rename the label or modify customer files.

## Verification

Regression tests execute the real command/snapshot/selection path with a
temporary subprocess that emits raw device metadata. Fresh Python processes
run with both forced ASCII and UTF-8 environments. Cases include UTF-8 Cyrillic,
uppercase CP866/CP1251 labels, another drive alongside a legacy label, invalid
diagnostic bytes, reserved media, unsafe paths and UTF-8 configuration text.

The native Nix check additionally exercises the pinned util-linux JSON writer
with the relevant byte sequences. These are isolated metadata tests; they do
not mount or alter physical storage.

```bash
python3 -m unittest discover -s tests -p test_usb_automount.py -v
nix build --no-link .#checks.x86_64-linux.usb-automount
```

## Check on the kiosk

1. Build and boot/install the updated image. A configuration-only change cannot
   replace the automounter in an older image.
2. Keep the existing failing drive's Cyrillic label, including uppercase
   letters, and insert it. Do not format it or rename its files for this test.
3. Open the website's upload control. Expect the drive in the USB-only list;
   open a photo folder, check previews and upload a photo.
4. Insert an additional Latin-labelled drive and confirm both are available.
5. Remove/reinsert the Cyrillic-labelled drive and repeat after a browser
   session reset. If available, repeat with FAT32, exFAT and NTFS media.

If the drive still fails, collect its filesystem and the service log from an
authorized maintenance session:

```bash
lsblk -o NAME,TRAN,FSTYPE,LABEL,MOUNTPOINTS
journalctl -b -u kiosk-usb-automount --no-pager
findmnt -rn -o TARGET,SOURCE,FSTYPE,OPTIONS
```

Do not assume the filesystem solely from the label. The original report did
not identify its filesystem; the physical-drive check remains necessary.

## Implementation references

- [util-linux 2.39.4 JSON writer](https://github.com/util-linux/util-linux/blob/v2.39.4/lib/jsonwrt.c)
- [util-linux 2.39.4 FAT probe](https://github.com/util-linux/util-linux/blob/v2.39.4/libblkid/src/superblocks/vfat.c)
- [Python subprocess text decoding](https://docs.python.org/3.12/library/subprocess.html)
- [Python codec error handling](https://docs.python.org/3.12/library/codecs.html#error-handlers)
