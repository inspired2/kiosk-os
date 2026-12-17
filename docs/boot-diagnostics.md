# Boot diagnostics without SSH

The 26.11 development image can save boot diagnostics onto its `KIOSK_CFG`
partition. This is useful when the screen is black and SSH is unavailable.
It captures evidence; enabling it does not select a different graphics driver.

## Collect a report

1. Build an image containing this feature and save your existing `kiosk.conf`
   before writing the USB image with `dd`.
2. Restore the configuration and add this line to the **local**
   `KIOSK_CFG/kiosk.conf`:

   ```ini
   boot_diagnostics=yes
   ```

   Keep `auto_install=no` while testing a live image. The diagnostic opt-in is
   read locally before any remote configuration download. Putting it only in
   the file referenced by `kiosk_config` does not enable collection.
3. Boot the affected computer and leave it running for about three minutes,
   even if the screen stays black.
4. Power off the computer before moving the USB drive to another computer.
   Open `KIOSK_CFG/KIOSK_DIAGNOSTICS/boot.txt` and provide that file for review.
5. Remove `boot_diagnostics=yes` or set `boot_diagnostics=no` after testing.

The current boot replaces the previous report. An early checkpoint identifies
the boot and image, followed by snapshots around 0, 30 and 90 seconds after
collection starts. Each report is bounded in size; commands have time limits.
The diagnostic mount is released when collection ends.

## What the report contains

- Image revision, Nixpkgs revision, kernel version and computer model.
- Pending systemd jobs and service state/exit codes, including network setup,
  configuration fetching, Plymouth, logind, Cage and SSH.
- Kernel messages and graphics device/connector information.
- Bounded Cage, Plymouth and logind journal entries, plus process names.

The collector does not copy raw configuration, SSH key material, browser
profiles, process arguments or process environments into the report. URLs in
captured text are redacted. A private copy of the local configuration is held
in RAM for the normal configuration loader; it is not part of the report.

## How to interpret a missing report

Collection starts in the main system, independently of network readiness and
graphical startup. It can capture failures in the boot-splash handoff, Cage
startup and Chromium launch after that point.

It cannot run if the machine fails before reaching the main system. No report
can also mean that the opt-in was not in the local file, the new image was not
used, or the configuration volume could not be found or written. Absence of a
file alone does not establish a graphics-driver failure.

## Configuration-volume handling

Preparation reads the FAT configuration partition read-only. When opted in,
it saves an exact local configuration snapshot in a root-only directory under
`/run`, unmounts the read-only view, and opens the partition read-write for the
report. The configuration fetcher uses that RAM snapshot instead of mounting
the same block filesystem with conflicting read-only flags.

The snapshot remains until reboot so that a delayed `network-online.target`
cannot make the loader lose its configuration after collection ends. Remote
configuration still has its ordinary precedence. No network service, desktop
or maintenance shell is enabled by this feature.

## Remaining boot verification

The `usb-picker-session-startup` check proves portal readiness under headless
Cage. It substitutes a probe for Chromium and does not test the real graphics
hardware, boot-splash handoff, systemd/PAM session or browser rendering.
A successful build therefore still requires a boot test on the target kiosk.
