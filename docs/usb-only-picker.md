# USB-only upload picker

Branch: `feat/usb-only-picker`.
Base: `feat/configurable-locale` at
`225163f78a8e04fe1d5005c01ccf6e5dc79f456b`, including the USB UTF-8 filename fix.

This branch replaces Chromium's upload dialog with a small picker that starts
at a list of mounted customer USB drives. It keeps the Cage session used by the
locale branch. The separate configurable-controls/Sway branch is not included.

## Configuration and customer workflow

Use the existing effective `kiosk.conf` settings:

```ini
homepage=https://astrafoto.ru
browser_mode=fullscreen
removable_devices=yes
locale=ru_RU.UTF-8
```

Keep the existing network and whitelist settings. If `kiosk_config` fetches a
remote configuration, put these settings in that remote file too: the existing
local/remote precedence is unchanged. Set `locale=en_US.UTF-8` for English
picker labels. No new configuration key is required; the restricted picker is
always used by this branch's kiosk launcher.

1. Connect the customer USB drive and open the website's file upload control.
2. Select a drive from **USB-накопители / USB drives**. The first version uses
   stable names such as `USB 8:17`, rather than the volume's untrusted label.
3. Open its folders and select files. Double-click or select a folder and press
   **Открыть / Open** to enter it. Multiple selection is available when the
   website requests it; Ctrl+A selects files in the current folder, and Shift
   selects a range. Normal keyboard search works within the list.
4. Press **Открыть / Open** to return the selected files to the website.

The picker has no Home, filesystem root, Recent, network locations, editable
address field, or arbitrary path entry. **Назад / Up** at the drive root returns
to the USB-device list. Escape or **Отмена / Cancel** closes the picker. With no
mounted customer drive, it asks the customer to connect one. A removed or
replaced drive clears its old selection. Supported file-type filters supplied
by the website are applied without letting the website add locations.

### Deliberate limits of this version

- Files can be selected from a folder, including multiple photos. A website's
  **upload an entire folder** request is cancelled: returning a directory would
  let Chromium perform its own recursive traversal, including symbolic links
  that this picker rejects.
- Save/download dialogs are cancelled. Customer media remains read-only.
- This is a file list with names and sizes, not an image-thumbnail browser.
- Only filesystems already supported by the automounter are shown: FAT,
  exFAT, and NTFS through the existing kernel drivers. Unsupported filesystems,
  internal disks, boot/configuration partitions and unmounted directories do
  not become selectable drives.
- The picker is not a filesystem sandbox for all of Chromium. It restricts
  this upload-selection flow and guards the native dialog fallback. Browser
  permissions, website URL policy and system hardening remain separate.
- A drive removed after selection can still cause the website's upload to
  fail. Keep it connected until the website reports completion.

## How it is connected

`lib/kiosk-usb-picker.nix` packages the custom GTK3 portal backend, a guarded
browser wrapper and a private D-Bus session. The launcher starts the backend,
waits for its bus name, starts the standard xdg-desktop-portal frontend and waits
for FileChooser version 3 or later before starting Chromium. Only the custom
FileChooser backend is configured. The private bus has no service-activation
directories, so it cannot start a generic chooser or leave activated helper
processes behind.

`scripts/kiosk-picker-session.py` supervises both helpers and Chromium. A helper
failure closes that browser session. Normal browser exit also stops the
helpers and their process groups. The existing launcher then removes the
temporary profile, and systemd restarts Cage as before. Locale variables are
inherited from the effective configuration and GTK settings are held in memory.

The pinned Chromium chooses its portal asynchronously and can otherwise cache
a native GTK chooser. The browser therefore uses a patched GTK3 library whose
native file chooser cannot be shown or mapped. Its native fallback is cancelled.
A small loader checks the actual immutable GTK library before Chromium starts
and refuses an unguarded GTK3 or a preloaded GTK4. The custom portal uses an
ordinary GTK window and list, so this native-chooser guard does not hide it.
GTK3, Chromium and Cage version assertions require a review of this integration
when those dependencies change. The Chromium binary itself is unchanged; only GTK3
and the lightweight wrappers are rebuilt.

The reviewed Cage version does not expose xdg-foreign window exporters. This
also avoids Chromium 138's asynchronous native-dialog parent callback during
cancellation. Moving the guard to another compositor requires a fresh review
of that callback's lifetime.

`scripts/kiosk_usb_picker.py` accepts the automounter's current read-only mounts
under `/run/media/kiosk/USB-MAJOR-MINOR`. It verifies their filesystem type,
mount flags, USB ancestry, mount ID, device number and disk generation. Path
traversal is relative to open directory descriptors and never follows symbolic
links. Entries from another mount, special files, `..` and absolute paths are
rejected. Selection is checked again immediately before returning file URIs.
Cyrillic names remain UTF-8 throughout the picker and its D-Bus response.

## Build and verification

On Linux with Nix:

```sh
python3 -m unittest discover -s tests -v
nix build --no-link \
  .#checks.x86_64-linux.usb-picker-backend \
  .#checks.x86_64-linux.usb-picker-gtk-guard
nix build .#iso
```

The Build ISO workflow runs these tests when pushed to `feat/usb-only-picker`,
then uploads the ISO as `kiosk-os-iso`. A text configuration update alone cannot
install this code; boot the new image or install the newly built version using
the existing installation workflow.

Automated checks exercise the filesystem boundary, request options and
cancellation, Cyrillic names, device removal/replacement, real subprocess
lifecycle and existing stateless browser behavior. Native Nix checks import the
packaged GTK/GIO dependencies in both locales, round-trip portal Variants and
GTK list objects, and verify guarded GTK loading and native chooser method
overrides. They run without opening a display.

## Acceptance test on the kiosk

The actual Wayland dialog and physical USB behavior require this test on the
target system; the development host cannot substitute for it.

1. Boot the new image with `locale=ru_RU.UTF-8` and `removable_devices=yes`.
   With no customer drive inserted, open AstraFoto's upload control. Expect the
   USB-only window with a Russian connect-drive message. Check the first upload
   immediately after startup as well as a later upload.
2. Insert a drive containing `Фото/Отпуск/Семья 01.jpg`. Open each folder and
   upload the file. Verify that Cyrillic names are readable in the picker and
   that the site receives the selected photo.
3. Upload several photos using Ctrl+A and Shift selection. Check the website's
   file-type filters and cancellation. The picker should close and return
   focus to Chromium after Open or Cancel.
4. At the drive root, press Up/Backspace repeatedly. Try Ctrl+L and typing `/`,
   `/home/kiosk`, or `/etc`; none should open a path-entry control or expose the
   system filesystem. A symbolic link placed on a supported test drive must
   not become a selectable path.
5. Test FAT32, exFAT and a clean NTFS drive, two drives together, and a
   multi-partition drive. The kiosk boot device and `KIOSK_CFG` must not appear.
6. Remove the selected drive while the picker is open. Reinsert it, including
   another drive that reuses the same device name. The old selection must be
   cleared; no stale file should be submitted.
7. Cancel and reopen the picker several times. Close the last browser window,
   wait for the homepage to restart, and repeat an upload. Confirm that prior
   customer selections, the browser profile and picker navigation are cleared.
8. Re-test Home, disabled translation prompts, Win+Space RU/EN switching and
   the configured Chromium locale. Repeat once with `locale=en_US.UTF-8`.
9. With administrator access in a test image, terminate the portal backend
   while its window is open. Expect the browser session to restart cleanly,
   not the ordinary GTK file chooser or a permanent black screen.

For startup failures, an authorized administrator can inspect:

```sh
journalctl -b -u cage-tty1 --no-pager
systemctl status kiosk-usb-automount
journalctl -b -u kiosk-usb-automount --no-pager
findmnt -rn -o TARGET,SOURCE,FSTYPE,OPTIONS
```

An unavailable portal or rejected GTK library must fail closed. Do not remove
the guard or enable a generic chooser backend to hide a startup failure.

## Implementation references

- [xdg-desktop-portal FileChooser backend contract](https://flatpak.github.io/xdg-desktop-portal/docs/doc-org.freedesktop.impl.portal.FileChooser.html)
- [Portal backend selection](https://flatpak.github.io/xdg-desktop-portal/docs/portals.conf.html)
- [Chromium 138 chooser selection](https://github.com/chromium/chromium/blob/138.0.7204.49/ui/shell_dialogs/shell_dialog_linux.cc)
- [Chromium 138 GTK loading](https://github.com/chromium/chromium/blob/138.0.7204.49/ui/gtk/gtk_compat.cc)
- [Pinned portal 1.18.4 FileChooser implementation](https://github.com/flatpak/xdg-desktop-portal/blob/1.18.4/src/file-chooser.c)
