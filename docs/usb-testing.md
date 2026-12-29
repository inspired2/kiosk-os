# USB automount testing

## Build and configuration

The current [v2.1.1 release](releases/v2.1.1.md) adds persistent remote
configuration and keeps the USB implementation and dependency pin from v2.0.1.
The upgrade validation described below records the earlier v2.0.1 baseline.

The v2.0.1 release retains the USB-only picker, image previews and Cyrillic
volume-label support while upgrading the dependency pin to NixOS 26.11.
See the [release notes](releases/v2.0.1.md) and
[upgrade guide](nixos-26.11-upgrade.md) for the pin, confirmed hardware checks
and remaining validation limits. The earlier v1.1.0 release remains available
with its original NixOS 24.11 dependency pin.

Build the chosen branch using `nix build .#iso` (Linux x86_64 with Nix and
flakes), or select that branch in the **Build ISO** workflow on GitHub Actions.
Pushes to `main` and version tags also start the workflow automatically.
The Build ISO workflow runs the Python and native checks, builds the ISO and
uploads the image and checksum as the `kiosk-os-iso` workflow artifact.
Download the artifact from the Actions run, unpack it and flash the ISO to a
spare device using your usual method. Do not overwrite your working kiosk until
validated.

The corrected ISO already contains a 64 MiB FAT32 partition labeled
`KIOSK_CFG`, with `kiosk.conf` in its root. After flashing the whole device,
unplug and reconnect it, then edit that file. `dd` alone could not create
this partition in older images because it was absent from those images.

Use the existing configuration mechanism, with at least:

```ini
connection=wired
dhcp=yes
homepage=https://your-kiosk-website.example
browser_mode=kiosk
removable_devices=yes
auto_install=no
```

Keep your actual homepage, network and remote URL settings. `auto_install=no`
is a local boot configuration setting; the installer deliberately cannot be
enabled by a remote configuration. If using a remote config, put
`removable_devices=yes` in the remote file because it overrides the local one.
Boot from the newly built ISO or install that version; changing only the text
configuration on an old image cannot install the new service.

## Browser-close and configuration-partition regression checks

1. Flash the corrected ISO to a spare USB device and reconnect it. Verify
   `lsblk -o NAME,SIZE,FSTYPE,LABEL,MOUNTPOINTS` shows a 64 MiB FAT32
   `KIOSK_CFG` partition. Do not select or format the `KIOSK_OS` filesystem.
2. Change `homepage` in `KIOSK_CFG/kiosk.conf`, keep `auto_install=no`, safely
   eject, and boot. Verify the browser opens the changed homepage and does
   not enter the disk installer.
3. Close the last Chromium tab/window. The homepage should reopen after
   roughly two seconds plus browser startup time. Repeat several times.
4. Repeat with a configured wallpaper. Closing the browser must also end
   its wallpaper subprocess so the whole Cage session can restart.
5. Upload a file from a second USB drive, close the browser, and upload again
   after it restarts. Confirm the working USB automount behavior is retained.

For an administrator with shell access, inspect
`systemctl status cage-tty1` and
`journalctl -b -u cage-tty1 --no-pager` if a black screen persists. A blank
screen caused by the separate display-idle setting should be checked apart
from an exited browser. Each browser launch now gets its own temporary profile;
see [Browser session reset](browser-session-reset.md) for cleanup behavior and
the website acceptance check.

## Hardware acceptance checks

1. With the kiosk running, attach a FAT32 drive with images. Wait a few seconds.
   In your web application open its upload control. In version 1.1 and later,
   select a drive from the USB-only list and follow the
   [restricted picker checks](usb-only-picker.md). Earlier automount-only
   branches use Home > USB or `/run/media/kiosk` in the ordinary chooser.
2. Repeat with FAT16, exFAT and a clean NTFS drive, including a multi-partition drive,
   a drive without a partition table, and a drive connected before boot.
3. Attach two drives, verify both are visible, and remove/reinsert each. Verify
   removed directories disappear and rapid reinsertion does not retain stale mounts.
4. Verify no writable USB mount, no system/boot disk mount in the USB directory,
   no automount of unsupported filesystems, and no desktop or file manager.
5. Set `removable_devices=no` in the effective config and reboot. The USB folder
   should remain empty; keyboard and mouse must continue to function.
6. Re-test Chromium file selection, upload completion, fullscreen shortcuts,
   browser crash recovery, session cleanup and the installer flow separately.

For an authorized administrator with shell access (e.g. a development VM):

```sh
systemctl status kiosk-usb-automount
journalctl -b -u kiosk-usb-automount --no-pager
lsblk -o NAME,TRAN,FSTYPE,LABEL,MOUNTPOINTS
findmnt -rn -o TARGET,SOURCE,FSTYPE,OPTIONS | grep /run/media/kiosk/
ls -l /home/kiosk/USB/
```

The SSH startup and multiple-key fixes described in
[SSH administration](ssh-administration.md) are retained. The v2.0.1 acceptance
journal confirms a public-key administrator login on the installed kiosk.
Login with every configured key, rejection of removed keys and disabling SSH
remain separate acceptance checks.

## Validation and limitations

`python3 -m unittest discover -s tests -v` checks the selection policy,
configuration gating and mount command construction using synthetic devices and
mocks. This is not a real mount test.

**Historical v1.1.0 baseline (NixOS 24.11):** the generated browser-restart
service, policy and launcher were evaluated with that release's pin. Six
launcher subprocess checks covered normal/error browser exit with no, local
and remote wallpaper; each preserved the exit status and reaped wallpaper.
Browser and wallpaper executables were test substitutes, not a real graphical
session. This history does not verify the upgraded dependency set; current
26.11 results are recorded in the [upgrade guide](nixos-26.11-upgrade.md).

The image build additionally checks partition labels and sizes,
configuration-file bytes, and BIOS/UEFI boot entries. Real boot, browser-close
recovery and file-picker behavior still need the target-system checks above.

The root service uses the kernel filesystem drivers directly, with no UDisks,
udiskie, polkit changes or desktop packages. A filesystem can still contain
malformed or hostile data; read-only/noexec flags are not a complete security
boundary. Keep the kernel and Chromium updated. The 24.11 pin belongs to the
published v1.1.0 baseline; v2.0.1 uses NixOS 26.11. Complete the relevant
automated and hardware checks when updating the image or deploying new hardware.
Version 1.0 and earlier automount-only branches retain the ordinary Chromium
file picker, which may allow browsing other readable local paths. Version 1.1
restricts upload selection as described in [the picker guide](usb-only-picker.md).
Neither change is a filesystem sandbox or a complete kiosk security audit.
Also, the existing configuration loader looks for a partition labeled KIOSK_CFG
without proving it is on the trusted boot disk; protect the boot/config media
and harden that loader before exposing uncontrolled boot-time USB insertion.
A USB drive left physically connected stays accessible to subsequent users.
The separate idle-session implementation is unchanged. Browser profile isolation
and cleanup have subprocess regression tests; an actual graphical browser and
website session still require the checks in the browser-session guide.
