# Cyrillic filenames in the upload dialog

For a drive that does not mount when its **volume label** contains Cyrillic,
see [Cyrillic USB volume labels](usb-volume-labels.md). This page describes file
and folder names after mounting.

This focused fix applies to `feat/configurable-locale`, based on commit
`158d00d43095fb5730082ebc11afce5ca80b882b`. It keeps the existing Cage session and
the previously tested locale, Home, translation and fresh-profile behavior.

## Cause

Russian dialog labels render correctly, but Russian file and directory names
appear as question marks. The automounter previously supplied no filename
encoding option. The pinned Linux 6.6.94 configuration has:

```text
CONFIG_FAT_DEFAULT_CODEPAGE=437
CONFIG_FAT_DEFAULT_IOCHARSET="iso8859-1"
# CONFIG_FAT_DEFAULT_UTF8 is not set
```

FAT stores long filenames as Unicode. Under these defaults, the kernel converts
them to ISO-8859-1 for userspace. Its `uni16_to_x8()` conversion emits a literal
`?` when a character is not representable. Russian letters therefore disappear
before the browser or file picker receives the name. The driver uses its direct
UTF-16-to-UTF-8 conversion when `utf8=1` is supplied.

This confirms a code defect matching the symptom. The user's affected USB
filesystem was not identified, so the final diagnosis for that particular drive
still depends on the hardware acceptance check.

## Change

The automounter now appends a filesystem-specific option:

| Filesystem | Linux driver | Filename option |
| --- | --- | --- |
| FAT16/FAT32 | `vfat` | `utf8=1` |
| exFAT | `exfat` | `iocharset=utf8` |
| NTFS | `ntfs3` | `iocharset=utf8` |

VFAT uses its dedicated `utf8` switch because the kernel documentation advises
against `iocharset=utf8` for that driver. exFAT and NTFS3 already default to
UTF-8 in the pinned kernel; making their options explicit keeps filename
handling consistent across all supported USB media.

The options remain read-only with `nodev,nosuid,noexec`, the kiosk UID/GID and
the original permission masks. The fix does not rename files or modify their
contents. No `kiosk.conf` encoding setting is needed. It works independently of
whether the browser interface is Russian or English.

Legacy FAT short names have a separate OEM codepage. This fix does not guess or
force a Russian codepage for every drive; doing so could misinterpret other
media. It corrects the Unicode filename path used by ordinary long filenames.

## Verification

The existing mount regression now exercises the real `attach()` command path
for `vfat`, `exfat`, `ntfs` and `ntfs3` with `C`, `en_US.UTF-8` and `ru_RU.UTF-8`
environment values. It checks the correct driver-specific UTF-8 option together
with the read-only, security, ownership and permission-mask options. Mount and
device access are mocked, so this is not a real filesystem mount test.

Native checks of the pinned GLib 2.82.1 filename functions preserve
`Фотографии`, `Ёлка_семья_01.jpg` and `Владивосток — 2026.png` under both supported
UTF-8 locales. Literal `????_01.jpg` remains question marks, confirming that the
UI cannot reconstruct characters already lost during mount-time conversion.
These library checks do not launch a graphical file dialog.

Run the source suite with:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -v
```

## Deploy and check

1. Apply the fix to `feat/configurable-locale` and push that branch. Its existing
   Build ISO workflow runs the tests and builds the updated image.
2. Boot the new image using the same working `kiosk.conf`. A config-only change
   cannot update the automount program in an older image. For an internal-drive
   kiosk, booting a new USB image does not update the installed system.
3. Use a test photo whose name displays correctly on another PC, for example
   `Фотографии/Семья_Ёлка_01.jpg`, alongside `photo_01.jpg`. Reconnect the customer
   USB after booting so it is mounted by the updated service.
4. Open the website's upload dialog. Verify the Russian directory and filename,
   navigate into the directory, select the file and verify the site receives it.
   Reopen the dialog and repeat after a fresh browser session.
5. If a name remains wrong, record the drive's filesystem and whether the same
   name displays correctly on another PC. With authorized diagnostic shell
   access, these commands show the filesystem and actual mount options:

   ```sh
   lsblk -o NAME,TRAN,FSTYPE,LABEL,MOUNTPOINTS
   findmnt -rn -o TARGET,SOURCE,FSTYPE,OPTIONS
   journalctl -b -u kiosk-usb-automount --no-pager
   ```

Check the customer mount under `/run/media/kiosk/USB-...`, rather than the
separate `KIOSK_CFG` boot-configuration partition. The original locale branch's
SSH setup has not been changed by this patch.

## Primary references

- [Linux 6.6 VFAT options and Unicode conversion](https://docs.kernel.org/6.6/filesystems/vfat.html)
- [Linux 6.6.94 FAT conversion implementation](https://git.kernel.org/pub/scm/linux/kernel/git/stable/linux.git/tree/fs/fat/dir.c?h=v6.6.94)
- [Linux 6.6 NTFS3 filename options](https://www.kernel.org/doc/html/v6.6/filesystems/ntfs3.html)
- [GLib filename charset selection](https://docs.gtk.org/glib/func.get_filename_charsets.html)
- [GLib filename display conversion](https://docs.gtk.org/glib/func.filename_display_name.html)
