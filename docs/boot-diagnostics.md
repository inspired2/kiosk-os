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
- Bounded Cage, Plymouth and logind service journal entries, plus process names.
- A separate `kiosk session output` section with Cage and inherited launcher,
  picker and browser stdout/stderr. The launcher records entry, progress and
  its exit status without printing its configuration or command line.

The collector does not copy raw configuration, SSH key material, browser
profiles, process arguments or process environments into the report. URLs and
recognized home, USB, document-portal and disposable-profile paths in captured
text are redacted. For an unquoted private path, the remainder of that line is
removed because filenames can contain spaces. A private copy of the local
configuration is held in RAM for the normal configuration loader; it is not
part of the report.

Cage opens a PAM login session. Its processes can belong to a `session-*.scope`
unit, so collecting only `journalctl -u cage-tty1` can show restart failures
while missing the program's actual error. The service assigns the inherited
journal streams the `kiosk-session` identifier. The collector queries that
identifier and the stdout/stderr transport separately from the service filter;
it does not collect every message from the kiosk user or every login session.
See the systemd documentation for
[PAMName and SyslogIdentifier](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html).

An `active/running` sample is not enough to establish a successful launch.
Read `NRestarts` and the surrounding lifecycle journal as well: a fast restart
loop can be sampled during a newly started attempt. Exit status 1 by itself
does not identify whether Cage, the launcher, the picker or Chromium failed.

## How to interpret a missing report

Collection starts in the main system, independently of network readiness and
graphical startup. It can capture failures in the boot-splash handoff, Cage
startup and Chromium launch after that point.

It cannot run if the machine fails before reaching the main system. No report
can also mean that the opt-in was not in the local file, the new image was not
used, or the configuration volume could not be found or written. Absence of a
file alone does not establish a graphics-driver failure.

## Visible boot when no report is created

Use the separately selected diagnostic image when the correct local setting
is present but no report appears. It disables the boot splash, shows kernel
and systemd startup status, and mirrors the collector's bounded progress and
sanitized errors to the console. It uses the same kernel and kiosk modules as
the standard image. The report's build identity includes `imageVariant`.

The `diagnostic/nixos-26.11` branch selects this image in **Build ISO**. Other
branches and release tags select the standard image. The diagnostic artifact
is named `kiosk-os-iso-diagnostics`, and its ISO filename ends in
`-diagnostics.iso`. Locally, the equivalent build command is:

```bash
nix build .#iso-diagnostics
```

The supplied diagnostic `KIOSK_CFG/kiosk.conf` already enables collection and
sets `auto_install=no`. If replacing it with your own configuration, retain
`boot_diagnostics=yes` in that local file.

After booting, allow about three minutes for collection. If `boot.txt` is still
absent, photograph the last visible boot messages or record the boot from the
start. Look for messages beginning `[kiosk-diagnostics]`, such as
`prepare`, `device-missing`, `mount-ro`, `mount-rw`, `write-report`, or
`first-report-written`. The phase and error distinguish failure to reach the
collector from discovery, mounting and writing failures. If the screen goes
black before these messages, a recording can preserve the preceding output.

This diagnostic image is for investigation; a successful boot with the splash
disabled is evidence to compare with the standard image, not hardware acceptance
of the standard image.

## Real FAT-volume integration check

`boot-diagnostics-vm` boots the production diagnostics and configuration-loader
services in a NixOS VM with a preseeded FAT32 `KIOSK_CFG` volume attached as USB
storage. It verifies the first report, the complete 0/30/90-second capture,
unmounting, reading the report back through a fresh FAT mount, and loading the
preserved local configuration after deliberately delayed network readiness.
It also runs a small stdout/stderr probe with the production Cage service's
evaluated journal/TTY settings and PAM configuration, including a child in a
login-session scope. Its output must appear in the report while an unrelated
same-user journal stream and private path/URL contents remain excluded.
It uses the actual collector and mount tools; the existing Python unit tests
remain a separate layer of checks.

```bash
nix build --no-link -L .#checks.x86_64-linux.boot-diagnostics-vm
```

The workflow requires this check before producing an ISO. Running the VM needs
KVM and the NixOS test facilities; failure or an unavailable test environment is
not treated as a pass. A passing VM check establishes collector behavior in the
guest, while the actual laptop's early boot and display hardware still need the
physical diagnostic boot.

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

The retained snapshot stays root-only (`0600` in a `0700` directory). After
selecting the effective local/remote settings and restoring `auto_install`,
the configuration loader publishes `/etc/kiosk/config` as `root:kiosk 0640`.
The browser launcher and idle watcher can read it, root can update it, and
unrelated accounts cannot read it. This explicitly sets runtime permissions
instead of inheriting the snapshot's root-only mode through `cp`.

The FAT-volume VM check reads the published file as `kiosk`, rejects writes
by that user and access by an unrelated account, and rechecks that the private
diagnostic snapshot remains inaccessible to `kiosk`.

## Remaining boot verification

The `usb-picker-session-startup` check proves portal readiness under headless
Cage. It substitutes a probe for Chromium and does not test the real graphics
hardware, boot-splash handoff, systemd/PAM session or browser rendering.
A successful build therefore still requires a boot test on the target kiosk.
