# USB-only upload picker

The USB-only upload picker is included in `main` starting with version 1.1.0.
It replaces Chromium's upload dialog with a small picker that starts at a list
of mounted customer USB drives. It keeps the existing Cage session and
configurable Russian/English locale.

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
always used by the kiosk launcher.

1. Connect the customer USB drive and open the website's file upload control.
2. Select a drive from **USB-накопители / USB drives**. The picker uses
   stable names such as `USB 8:17`, rather than the volume's untrusted label.
3. Open its folders and select files. Double-click or select a folder and press
   **Открыть / Open** to enter it. Multiple selection is available when the
   website requests it; Ctrl+A selects files in the current folder, and Shift
   selects a range. Normal keyboard search works within the list. Photo
   thumbnails appear beside filenames, and the selected photo has a larger
   preview on the right. With multiple files selected, the focused selected
   file is previewed.
4. Press **Открыть / Open** to return the selected files to the website.

The picker has no Home, filesystem root, Recent, network locations, editable
address field, or arbitrary path entry. **Назад / Up** at the drive root returns
to the USB-device list. Escape or **Отмена / Cancel** closes the picker. With no
mounted customer drive, it asks the customer to connect one. A removed or
replaced drive clears its old selection. Supported file-type filters supplied
by the website are applied without letting the website add locations.

### Image previews

Previews are enabled automatically; there is no new `kiosk.conf` setting.
JPEG, PNG, WebP, GIF, BMP and TIFF raster images are supported. Thumbnails fit
within 96 × 96 pixels, and the selected-photo preview fits within 360 × 360
pixels. Both preserve aspect ratio and avoid enlarging small images. EXIF
orientation is applied; animations show their first frame.

The picker loads visible thumbnails in the background and prioritizes the
selected photo. A slow, corrupt or unsupported image shows a file icon and an
unavailable-preview message when selected. The file remains selectable if the
website's filter accepts it. Preview support does not change the original
file or the bytes uploaded to the website.

Preview decoding is limited to 128 MiB per source file, 120 million source
pixels, 512 MiB of decoder address space, four CPU seconds and five elapsed
seconds. Some large or complex images within the size limits may still exceed
the memory or time limit. HEIC/HEIF, camera RAW, SVG and PDF previews are not
included. A missing preview does not prohibit an otherwise permitted upload.

Images are held in memory only. Navigating away, cancelling the picker,
removing a drive or ending the browser session clears the old previews.

### Deliberate limits of this version

- Files can be selected from a folder, including multiple photos. A website's
  **upload an entire folder** request is cancelled: returning a directory would
  let Chromium perform its own recursive traversal, including symbolic links
  that this picker rejects.
- Save/download dialogs are cancelled. Customer media remains read-only.
- The picker provides a file list with thumbnails and one selected-photo
  preview. It does not provide full-size image viewing or photo editing.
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

On the NixOS 26.11 branch, `XDG_DESKTOP_PORTAL_DIR` points to a dedicated store
directory containing both `kiosk.portal` and `portals.conf`. Portal 1.22.1 uses
that directory for both backend discovery and policy selection. Keeping the
files together preserves `default=none` and `FileChooser=kiosk`; the obsolete
`NIX_XDG_DESKTOP_PORTAL_DIR` is cleared.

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

The reviewed Cage version does not expose xdg-foreign window exporters.
Chromium's native-dialog parent callback and cancellation lifetime are reviewed
for each pinned version; see the [26.11 upgrade guide](nixos-26.11-upgrade.md)
for the current review. Moving to another compositor requires a fresh review.

`scripts/kiosk_usb_picker.py` accepts the automounter's current read-only mounts
under `/run/media/kiosk/USB-MAJOR-MINOR`. It verifies their filesystem type,
mount flags, USB ancestry, mount ID, device number and disk generation. Path
traversal is relative to open directory descriptors and never follows symbolic
links. Entries from another mount, special files, `..` and absolute paths are
rejected. Selection is checked again immediately before returning file URIs.
Cyrillic names remain UTF-8 throughout the picker and its D-Bus response.

`scripts/kiosk_usb_previews.py` uses one worker and at most one disposable
decoder process. It passes a verified, read-only regular-file descriptor to
`scripts/kiosk-image-preview.py`; the decoder receives no filename or shell
command from the USB drive. The file and mount identity are checked again
after decoding, before accepting pixels. Symbolic links, nested mounts,
special files and replaced devices follow the same rejection rules as file
selection.

Only the separate, resource-limited decoder imports Pillow. Its allowlisted
raster codecs produce a small, strictly checked raw RGBA response for GTK.
These process limits are not a complete operating-system sandbox. The
in-memory LRU cache is limited to 64 entries and 32 MiB, with the selected
image retained during eviction. Off-screen GTK thumbnails are released;
delayed callbacks cannot retain old pixel buffers or populate a new request.

## Build and verification

On Linux with Nix:

```sh
python3 -m unittest discover -s tests -v
nix build --no-link \
  .#checks.x86_64-linux.usb-picker-backend \
  .#checks.x86_64-linux.usb-picker-gtk-guard \
  .#checks.x86_64-linux.usb-picker-previews \
  .#checks.x86_64-linux.usb-picker-gtk-lifecycle \
  .#checks.x86_64-linux.usb-picker-session-startup
nix build .#iso
```

The Build ISO workflow runs these tests before building the image, then uploads
the ISO and checksum as the `kiosk-os-iso` Actions artifact. Version tags also
publish the versioned assets described in [Releasing](releasing.md). A text
configuration update alone cannot install this code; boot the new image or
install the newly built version using the existing installation workflow.

Automated checks exercise the filesystem boundary, request options and
cancellation, Cyrillic names, device removal/replacement, real subprocess
lifecycle and existing stateless browser behavior. Native Nix checks import the
packaged GTK/GIO dependencies in both locales, round-trip portal Variants and
GTK list objects and RGBA pixels, and verify guarded GTK loading and native
chooser method overrides. Preview tests cover real raster decoding, EXIF
orientation, corrupt input, bounded caches, stale callbacks, cancellation and
subprocess timeouts. The plain Python suite skips raster-codec tests when
Pillow is absent; the dedicated native Nix preview check always runs them
using the packaged Pillow and codecs. The loader, backend and preview checks
do not open a display. The GTK lifecycle check opens real dialogs under Xvfb.
The startup check uses headless Cage, the real D-Bus services and the production
session setup to verify that FileChooser becomes ready and the final child is
launched. It substitutes only that final browser command with a probe; it does
not establish that Chromium renders correctly on physical graphics hardware.

## Acceptance test on the kiosk

The actual Wayland dialog and physical USB behavior require this test on the
target system; the development host cannot substitute for it.

1. Boot the new image with `locale=ru_RU.UTF-8` and `removable_devices=yes`.
   With no customer drive inserted, open AstraFoto's upload control. Expect the
   USB-only window with a Russian connect-drive message. Check the first upload
   immediately after startup as well as a later upload.
2. Insert a drive containing `Фото/Отпуск/Семья 01.jpg`. Open each folder and
   upload the file. Verify that Cyrillic names are readable, a thumbnail
   appears beside the name, selecting it shows a larger preview on the right,
   and the site receives the original photo. Include a portrait JPEG with
   EXIF orientation, a transparent PNG and a WebP image.
   Repeat with a Cyrillic volume label, including uppercase letters. The drive
   should still appear under its stable USB identifier; see the
   [volume-label regression](usb-volume-labels.md).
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
   cleared along with its thumbnails and larger preview; no stale file should
   be submitted or displayed.
7. Cancel and reopen the picker several times. Close the last browser window,
   wait for the homepage to restart, and repeat an upload. Confirm that prior
   customer selections, previews, the browser profile and picker navigation
   are cleared.
8. Re-test Home, disabled translation prompts, Win+Space RU/EN switching and
   the configured Chromium locale. Repeat once with `locale=en_US.UTF-8`.
9. With administrator access in a test image, terminate the portal backend
   while its window is open. Expect the browser session to restart cleanly,
   not the ordinary GTK file chooser or a permanent black screen.
10. Scroll through a folder containing many photos and quickly change the
    selected photo. The interface should stay responsive and the larger
    preview should match the latest selection. Multi-selection and Open/Cancel
    must continue working while thumbnails load. Check a corrupt image and an
    unsupported format: no preview is expected, but a file allowed by the
    website must still be selectable. The website may separately reject it.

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
- [Chromium 159 chooser selection](https://github.com/chromium/chromium/blob/159.0.8154.58/ui/shell_dialogs/shell_dialog_linux.cc)
- [Chromium 159 GTK loading](https://github.com/chromium/chromium/blob/159.0.8154.58/ui/gtk/gtk_compat.cc)
- [Pinned portal 1.22.1 FileChooser implementation](https://github.com/flatpak/xdg-desktop-portal/blob/1.22.1/src/file-chooser.c)
- [Pinned portal 1.22.1 backend and policy search](https://github.com/flatpak/xdg-desktop-portal/blob/1.22.1/src/xdp-portal-config.c)
