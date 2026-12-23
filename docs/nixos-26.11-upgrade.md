# NixOS 26.11 upgrade

The `feat/nixos-26.11` branch upgrades the operating-system dependencies of
kiosk-os v1.1.0. It starts from commit
`3ffe71acd155009064a469c5b27df34f50c04841` and keeps the existing kiosk behavior
and configuration format. The published v1.1.0 release remains the reference
for rollback and comparison.

`VERSION` stays at `1.1.0` during this work. Historical release notes are
unchanged. Complete the automated checks and hardware acceptance below before
merging the upgrade and preparing a separately versioned release; do not
create or move a release tag for this development build.

## Dependency pin

[flake.lock](../flake.lock) pins the `nixos-26.11` input to Nixpkgs revision
`1a164748c5d5451df848db85587cb879247d700a`. Builds use that exact revision,
including in GitHub Actions.

| Component | Upgrade target |
|---|---|
| NixOS channel | 26.11 |
| Chromium | 159.0.8154.58 |
| GTK3 | 3.24.52 |
| Cage | 0.3.1 |
| xdg-desktop-portal | 1.22.1 |
| Python | 3.14.10 |
| Pillow | 13.0.0 |
| PyGObject | 3.58.1 |

Both the live image and installed configuration retain
`system.stateVersion = "24.11"`. This setting preserves NixOS compatibility
defaults for system state; it does not select the package release. Updating it
is not required to use the 26.11 dependencies.

## Configuration and integration changes

These are build-time NixOS migrations. Existing `kiosk.conf` keys retain their
meaning; no new key is required to opt into the new operating-system version.
A rebuilt image is required: editing `kiosk.conf` cannot upgrade an existing
installation's packages.

| Area | Change |
|---|---|
| Login/session restrictions | Replace removed `services.logind.extraConfig` with `services.logind.settings.Login`, retaining the existing virtual-console and reboot-key settings. |
| Early boot | Remove `boot.initrd.verbose`, which is unavailable with the 26.11 systemd initrd. Retain the quiet kernel, systemd and Plymouth settings. |
| Fonts | Replace the removed `noto-fonts-emoji` package alias with `noto-fonts-color-emoji`. |
| Wireless configuration | Replace `networking.wireless.userControlled.enable = true` with the current boolean option `networking.wireless.userControlled = true`. |
| ISO naming | Set `image.baseName` and `image.fileName` so the raw ISO and final USB image still use `kiosk-os.iso`. This keeps the `KIOSK_CFG` appender and artifact workflow connected to the correct file. |
| SSH startup | Account for the separate, preceding `sshd-keygen.service`. Runtime configuration and public-key validation still gate the SSH listener. |
| Browser and picker | Rebase the native GTK chooser guard onto GTK3 3.24.52 and review its integration against Chromium 159 and Cage 0.3.1. Retain explicit version checks for future dependency updates. |
| Portal discovery | Use `XDG_DESKTOP_PORTAL_DIR` for portal 1.22.1 and place both `kiosk.portal` and the restrictive `portals.conf` in that directory. The old Nix-specific variable is no longer read. |
| Continuous integration | Run the complete Python suite with the pinned Python, Pillow and OpenSSH packages, and add a mandatory native dialog lifecycle check before building the image. |

Keep `auto_install=no` for live USB testing. Enable disk installation only when
deliberately testing the installer on the intended target disk, whose contents
will be erased. Save the existing `kiosk.conf` separately before reflashing or
reinstalling.

Local and remote configuration precedence is unchanged. When `kiosk_config`
downloads a remote file successfully, that file replaces local settings except
for the local-only `auto_install` value. Include the complete browser, locale,
USB and SSH settings in the effective file. See the
[configuration reference](configuration.md) and
[SSH administration guide](ssh-administration.md).

## USB-only picker and GTK guard

Chromium still has a native file-picker fallback when its portal is
unavailable. The upgraded build retains the patched GTK3 chooser and loader
guard so that failure cannot expose the ordinary filesystem picker. The
restricted USB picker, photo previews and temporary browser profiles continue
to use the existing implementation.

The new `usb-picker-gtk-lifecycle` check runs actual GTK dialog operations under
Xvfb. It checks that repeated presentation keeps the native chooser hidden,
deferred cancellation occurs once, destruction removes a queued cancellation,
and ordinary GTK dialogs remain usable. This is separate from the existing
display-free loader/type check. CI treats failure to start or complete this
check as a build failure. Xvfb is a test dependency; the deployed kiosk still
uses Cage and Wayland.

The lifecycle test supplies the guarded GTK package's compiled GSettings
schemas, desktop schemas, icon themes, image loaders and fonts explicitly.
Writable XDG directories under the isolated build directory hold GTK state
and font caches. Resource checks run before display startup; the test does not
depend on a desktop session or a writable home directory on the CI runner.

The separate `usb-picker-session-startup` check exercises the actual backend,
portal frontend, private D-Bus bus and supervisor under headless Cage. It uses
the same session wrapper as production and substitutes only the final browser
command with a readiness probe. The probe must be reached before the timeout;
missing portal discovery is a test failure.

This check addresses the black screen reported after the first 26.11 image
booted. The old launcher exported `NIX_XDG_DESKTOP_PORTAL_DIR`, which the new
frontend ignores. Without the custom FileChooser interface, the supervisor
waits and never launches Chromium, while Cage can show its empty scene and
mouse pointer. In 1.22.1 the replacement `XDG_DESKTOP_PORTAL_DIR` overrides both
the backend and policy searches, so the two files must be kept together.
This is a source-confirmed startup incompatibility; the corrected image still
needs verification on the affected kiosk.

The backend and preview checks exercise the target PyGObject/GTK APIs and
Pillow decoder, including Cyrillic text, raw image buffers, EXIF orientation
and 16-bit grayscale images. Automated checks supplement the physical kiosk
tests below; they do not establish that the monitor, USB controller and
browser work together on the deployed machine.

## Build through GitHub Actions

Neither local Nix nor the GitHub CLI is required for this workflow.

1. After the branch is pushed, open the repository's
   [Actions page](https://github.com/inspired2/kiosk-os/actions) and select
   **Build ISO**.
2. Select **Run workflow**, choose **feat/nixos-26.11**, and start the run.
   A push to this branch also starts the workflow automatically.
3. Check that the run belongs to the intended branch and commit. All test
   steps, including **Check native file dialog stays hidden**, must pass before
   the ISO build is accepted.
4. Download the run's **kiosk-os-iso** artifact and extract it. It contains the
   ISO and `SHA256SUMS`; artifacts are retained for seven days.
5. In that extracted directory, verify the download:

```bash
sha256sum --check SHA256SUMS
```

Because `VERSION` is unchanged during development, the test artifact is named
`kiosk-os-v1.1.0-x86_64.iso`. Identify it by its Actions run and commit; it is a
development image with a different dependency pin from the published v1.1.0
release. Branch builds upload artifacts without publishing a GitHub Release.

Flash the complete image to the complete USB device as described in
[installation](installation.md), reconnect it and edit `KIOSK_CFG/kiosk.conf`.
The final Nix build output remains `result/iso/kiosk-os.iso` for maintainers
building locally.

## Verification status

Record results for the final branch commit before calling the upgrade ready.
The statuses below distinguish host checks, target-package checks and hardware
testing; a pending entry is not a pass.

| Check | Current result |
|---|---|
| Target native `usb-automount` check | PASS |
| Target native `admin-ssh` check, including generated live/disk configuration | PASS |
| Target native `hardware-firmware` check | PASS: reproduced missing AMD firmware before the fix; all three configured firmware trees, compressed file contents and kernel search paths pass after enabling shared firmware. |
| Target native `python-regressions` with Python 3.14.10, Pillow 13.0.0 and OpenSSH | PASS: all 202 tests, no skips, including effective-config permission normalization from private snapshots, remote/local fallback, offline diagnostics, session stream selection, private filename redaction and bounded startup downloads |
| Target native `usb-picker-backend` | PASS: packaged backend check in English and Russian UTF-8 locales |
| Target native `usb-picker-gtk-guard` | PASS: patched GTK builds; loader, type and incompatible-library checks pass |
| Target native `usb-picker-gtk-lifecycle` | Blocked locally: Xvfb cannot create its Unix listening sockets in this environment; mandatory in GitHub Actions |
| Target native `usb-picker-session-startup` | Blocked locally at Cage's display-socket creation; must pass in GitHub Actions |
| `boot-diagnostics-vm` with a real FAT32 USB volume | Evaluation, VM driver build, script type/lint checks and FAT32 fixture creation/readback pass, including production-PAM session logging and effective-config access checks as the kiosk user. VM execution, including these journal and access assertions, is blocked locally because `/dev/kvm` is unavailable; mandatory in GitHub Actions before building either ISO variant. |
| Packaged portal discovery and policy | PASS: both files are in the dedicated directory, the production launcher selects it, and `default=none` / `FileChooser=kiosk` are retained |
| Target native `usb-picker-previews` | PASS: target Pillow decoder and packaged executable checks |
| Live, installed and diagnostic NixOS evaluation and system closures | PASS: all three evaluate and build on 26.11, with the retained 24.11 state compatibility setting |
| Raw ISO filename | PASS: base name `kiosk-os`, configured and actual builder filename `kiosk-os.iso` |
| Complete ISO build and configuration-partition checks | Attempted locally; stopped during image generation before exhausting the 20 GiB workspace. Complete image and partition verification remain required in GitHub Actions. |
| Physical live USB and disk installation | Pending hardware acceptance |

The Python checks cover the picker adapter, USB paths, image decoder, preview
processes, browser session supervision, automount and SSH configuration. The
native checks additionally build and exercise the shipped packages. Test
output and a passing Actions run should accompany the final upgrade review.

The local build completed both system closures and reached the compressed
filesystem stage of the raw ISO. It did not produce a verified final USB ISO.
The existing final-image checks for `KIOSK_CFG`, configuration-file contents
and BIOS/UEFI boot entries remain enabled. The graphical lifecycle check also
remains mandatory: a local infrastructure failure is not treated as a pass.

## Reviewed upstream sources

- [Pinned NixOS ISO module](https://github.com/NixOS/nixpkgs/blob/1a164748c5d5451df848db85587cb879247d700a/nixos/modules/installer/cd-dvd/iso-image.nix)
- [Chromium 159 GTK loader](https://chromium.googlesource.com/chromium/src/+/refs/tags/159.0.8154.58/ui/gtk/gtk_compat.cc)
- [Chromium native GTK picker](https://chromium.googlesource.com/chromium/src/+/refs/tags/159.0.8154.58/ui/gtk/select_file_dialog_linux_gtk.cc)
- [Chromium Wayland dialog lifetime](https://chromium.googlesource.com/chromium/src/+/refs/tags/159.0.8154.58/ui/gtk/wayland/gtk_ui_platform_wayland.cc)
- [GTK 3.24.52 chooser implementation](https://github.com/GNOME/gtk/blob/3.24.52/gtk/gtkfilechooserdialog.c)
- [Cage 0.3.1 compositor source](https://github.com/cage-kiosk/cage/tree/v0.3.1)
- [Portal 1.22.1 backend and policy discovery](https://github.com/flatpak/xdg-desktop-portal/blob/1.22.1/src/xdp-portal-config.c)

## Hardware acceptance before release

A physical diagnostic log from revision `b4f0323` identifies a firmware
configuration omission in the live image. AMDGPU cannot load
`amdgpu/picasso_gpu_info.bin` and reports a fatal GPU initialization error.
Only the firmware framebuffer remains, while Cage repeatedly exits with
status 1. Networking, configuration loading and the installer gate finish
successfully. The same log also reports unavailable
`rtl_nic/rtl8168h-2.fw` firmware, although the Ethernet link comes up.

The live and diagnostic configurations had redistributable firmware disabled;
the installed configuration already enabled it through its all-hardware
profile. The shared kiosk configuration now explicitly enables
`hardware.enableRedistributableFirmware`, so all variants provide the firmware
through NixOS's normal kernel search path. The `hardware-firmware` check verifies
the actual configured firmware trees and validates compressed files before
the workflow produces an ISO:

```bash
nix build --no-link -L .#checks.x86_64-linux.hardware-firmware
```

This corrects the observed packaging error. A physical boot must still verify
the complete graphical session. A later complete physical capture from
revision `618a457` confirms that AMDGPU initializes, the `amdgpu` driver is
bound, `card1` and `renderD128` exist, and HDMI is connected. Configuration
loading and the installer gate also finish. Cage still repeatedly exits with
status 1 (31 restarts by about 108 seconds after boot), so hardware acceptance
has not passed.

That capture contains service/PAM lifecycle messages but no Cage or launcher
stderr. The collector's unit-only journal filter can miss output attributed
to the PAM login-session scope. The service now tags its journal streams as
`kiosk-session`, and the collector reads that bounded stream in a separate
section. The launcher also logs its exit status. This addresses the missing
failure evidence; it does not establish or correct the remaining startup
failure.

The subsequent capture from `9974b4e` identifies the launcher failure:
`/etc/kiosk/config: Permission denied`, followed by exit status 1. The private
diagnostic snapshot is `0600`; copying it into a fresh effective-config file
retained root-only access. The configuration loader now explicitly publishes
the final effective settings as `root:kiosk 0640` after all content rewrites,
while retaining the snapshot's private permissions. Regression coverage starts
with an absent destination and a real `0600` source; the VM check also reads
the result as the actual kiosk user and rejects unauthorized reads/writes.

That same capture contains repeated SquashFS Zstd decompression failures for
one compressed block. Its graphics snapshot shows only the simple framebuffer;
Cage falls back to Pixman and reaches the launcher before the configuration
access error. The log does not identify the origin of the corrupt data, and
the permission fix does not establish that the image/USB read errors or full
graphics startup are resolved. Verify the ISO against its artifact checksum
and compare the flashed system area with that ISO. Exclude the writable
`KIOSK_CFG` partition from a byte comparison after configuration or diagnostic
files have changed.

The supplied log
identifies an AMD Picasso/Raven GPU; it does not establish the failure mode on
the separately reported Intel Zenbook. A passing portal or firmware check
does not exercise the physical GPU or display.

Use the local-only `boot_diagnostics=yes` option described in
[Boot diagnostics](boot-diagnostics.md) when SSH is unavailable. It saves an
early checkpoint and later bounded reports to the configuration partition.
If the correct local setting and image are confirmed but no report appears,
use the separate `diagnostic/nixos-26.11` branch and its
`kiosk-os-iso-diagnostics` artifact. This variant shows boot messages and the
collector's progress; it does not establish or fix the cause of the black screen.

Remote configuration and wallpaper downloads now have 10-second connection
and 30-second total timeouts. This prevents a connected but stalled server
from holding the configuration service or browser launcher indefinitely;
the supplied AMD boot log shows configuration startup completing successfully.

Use the candidate built by the passing workflow. Keep the known working
v1.1.0 image available for comparison. Record the candidate commit, kiosk
hardware and results, including any failed case.

- [ ] Boot the live USB on the actual kiosk using the deployed firmware mode;
      confirm display, network, boot flow and the effective `KIOSK_CFG` settings.
- [ ] Install the candidate onto an intended test disk, remove the installation
      USB and reboot. Confirm the installed system and its `KIOSK_CFG` work.
- [ ] On both live and installed systems, connect USB drives with Cyrillic
      volume labels and Cyrillic file/folder names. Check readable labels and
      filenames in the picker and successful upload through the website.
- [ ] Test one drive with multiple supported partitions, including NTFS,
      exFAT, FAT32 and FAT16. Confirm every eligible partition appears, files
      remain read-only, and unplug/replug updates the picker without stale
      selections. See [USB testing](usb-testing.md).
- [ ] Verify image thumbnails and the larger selected-photo preview, including
      rotated JPEG and representative PNG/TIFF files. Navigate while previews
      load and remove a drive during preview generation; the picker must remain
      responsive without offering Home or the filesystem root.
- [ ] Select/upload photos on the approved website, then close the last browser
      window. Confirm the homepage returns with a fresh session and previously
      selected photos are absent. Repeat the reset and verify the Home button
      uses the effective configured homepage.
- [ ] Verify Russian/English interface locale, readable Cyrillic filenames,
      Win+Space layout switching and the expected initial layout after reset.
      Confirm translation prompts remain disabled and fullscreen lockdown holds.
- [ ] Confirm an unavailable or stopped picker service does not reveal the
      native filesystem chooser. Recovery should restore the restricted picker
      through the normal supervised session restart.
- [ ] With at least two valid `admin_ssh_key` entries, authenticate separately
      with each matching private key on both live and installed systems. Refuse
      an unconfigured key, password/keyboard-interactive authentication and
      direct root login. Remove one configured key and reboot: only the
      remaining administrator key should work.
- [ ] Set `admin_ssh=no` and reboot; confirm no SSH listener starts. Also check
      that missing or invalid administrator keys keep the listener disabled.
      Browser reset and USB uploads must continue to work when SSH is enabled.

After these checks pass, prepare the chosen new application version and its
release notes using the existing [release procedure](releasing.md).
