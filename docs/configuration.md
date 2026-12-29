# Configuration Reference

kiosk-os uses a simple `key=value` configuration format. Lines starting with `#` are comments.

## Config Loading Order

1. **USB partition** — If a partition labeled `KIOSK_CFG` exists on the boot drive, the file `kiosk.conf` is read from it
2. **Remote URL** — If `kiosk_config=` is set locally, an accepted remote configuration replaces the ordinary local settings
3. **Last good remote configuration** — If the request fails or its response is rejected, a saved configuration for that same URL is used
4. **Local/default fallback** — If no matching usable cache exists, the local configuration remains active; the image's default is used when no local configuration is available

The local `kiosk_config`, `auto_install`, and `boot_diagnostics` settings remain
local authorities. Remote or cached copies cannot change them. Ordinary settings
such as `homepage`, `locale`, `removable_devices`, and administrator SSH keys are
not merged with the local file when a remote or cached configuration is selected.

## Network

| Parameter | Values | Default | Description |
|---|---|---|---|
| `connection` | `wired`, `wifi` | `wired` | Network connection type |
| `dhcp` | `yes`, `no` | `yes` | Use DHCP for IP assignment |
| `wifi_ssid` | string | — | WiFi network name (required when `connection=wifi`) |
| `wifi_password` | string | — | WiFi password |
| `ip` | IP address | — | Static IP (only when `dhcp=no`) |
| `netmask` | netmask | `255.255.255.0` | Subnet mask |
| `gateway` | IP address | — | Default gateway |
| `dns` | IP address | — | DNS server |

## Browser

| Parameter | Values | Default | Description |
|---|---|---|---|
| `homepage` | URL | `https://example.com` | **Required.** Startup URL and the browser Home button's destination |
| `browser_mode` | `kiosk`, `fullscreen` | `kiosk` | Browser UI mode (see below) |
| `locale` | `ru_RU.UTF-8`, `en_US.UTF-8` | `en_US.UTF-8` | Chromium interface and native file chooser language |
| `whitelist` | domains (pipe-separated) | — | Only allow these domains. All others are blocked |
| `right_mouse_click` | `yes`, `no` | `yes` | *Planned.* Allow right-click context menu |

The Home button uses the same resolved `homepage` as the startup tab. An
accepted remote configuration supplies that URL; if the request fails, a matching
last-good configuration is preferred over the local/default configuration. The
destination must be permitted by your whitelist. The installer temporarily uses
its own start/Home URL while its override is active.

Home performs normal navigation within the current session. Closing the final
browser window starts the separate fresh session described in
[Browser session reset](browser-session-reset.md).

Chromium's built-in translation is disabled by the managed policy
`TranslateEnabled=false`. This suppresses the automatic translation proposal and
the browser's manual translate controls. No extra `kiosk.conf` setting is needed.

### Interface language

Set the language in the effective `kiosk.conf`:

```ini
# Russian browser prompts, menus and native file chooser
locale=ru_RU.UTF-8
```

Use `locale=en_US.UTF-8` for English. These are the two supported values; a
missing setting uses English, and an empty, unsupported or malformed value
logs a warning and falls back to English without stopping the browser.

Both locales are included in the image. One updated build is required to add
this setting; after that, changing between Russian and English only requires
editing the configuration and rebooting the kiosk. If `kiosk_config` fetches a
remote configuration successfully, that file replaces the local configuration:
put `locale` in the remote file in that case.

The launcher sets the language before each new Chromium session. The setting
does not translate website content or change the page layout. Win + Space
continues to switch between the fixed Russian and English keyboard layouts
regardless of the interface language. Session data is still cleared when the
last browser window closes.

### Browser Modes

| Mode | UI Elements | Escape possible? | Use case |
|---|---|---|---|
| `kiosk` | Nothing — no toolbar, no address bar, no buttons | No | Locked-down public terminals |
| `fullscreen` | Full toolbar (back, forward, address bar) in fullscreen | Yes (F11) | Internal apps where navigation is needed |

**`kiosk`** (default): Chromium runs in true kiosk mode. No UI elements, no way to exit fullscreen. The user can only interact with the web page. Best for public-facing terminals.

**`fullscreen`**: Chromium runs in fullscreen with the full toolbar visible (back button, forward button, address bar). The whitelist still protects against navigating to unauthorized domains — the address bar is visible but restricted. Tabs, bookmarks, downloads, and developer tools are disabled via Chromium policies.

## Display

| Parameter | Values | Default | Description |
|---|---|---|---|
| `wallpaper` | URL | — | Wallpaper image URL, downloaded at boot |
| `hide_mouse` | seconds (integer) | `0` | *Planned.* Hide cursor after N seconds of inactivity |
| `timezone` | tz string | `Europe/Berlin` | System timezone |
| `primary_keyboard_layout` | layout code | — | *Planned config key.* This USB build uses the fixed layouts described below. |

This USB build enables **Russian and English (US)** in Cage, with Russian as
the initial layout. Press **Win + Space** to switch in the browser or file
picker. The setting is applied before the compositor initializes its keyboard,
and each new Cage session starts in Russian. No `kiosk.conf` change is needed;
`primary_keyboard_layout` and `secondary_keyboard_layout` are not currently
used to select the layouts.

## Power Management

| Parameter | Values | Default | Description |
|---|---|---|---|
| `session_idle` | minutes (integer) | `0` | Reset browser session after N minutes of inactivity. `0` = disabled |
| `dpms_idle` | minutes (integer) | `0` | Turn off display after N minutes of inactivity. `0` = disabled. Any input wakes instantly |
| `scheduled_action` | see below | — | *Planned.* Execute commands on a schedule |

### Scheduled Actions

Format: `Day-HH:MM action:command`

Multiple days separated by spaces. The command is a shell command.

```ini
# Shutdown every weekday at 18:00
scheduled_action=Monday-18:00 Tuesday-18:00 Wednesday-18:00 Thursday-18:00 Friday-18:00 action:shutdown

# Reboot every day at 03:00
scheduled_action=Monday-03:00 Tuesday-03:00 Wednesday-03:00 Thursday-03:00 Friday-03:00 Saturday-03:00 Sunday-03:00 action:reboot
```

## Security

| Parameter | Values | Default | Description |
|---|---|---|---|
| `removable_devices` | `yes`, `no` | `yes` | Automatically mount supported customer USB storage read-only. Keyboards and mice always work |
| `shutdown_menu` | `yes`, `no` | `yes` | Allow Ctrl+Alt+Del shutdown menu |

## Remote Configuration

| Parameter | Values | Default | Description |
|---|---|---|---|
| `kiosk_config` | URL | — | Local bootstrap URL. Fetched on every boot; an accepted response overrides ordinary local settings, with a matching last-good cache as fallback |

### Last good configuration on an installed kiosk

No additional `kiosk.conf` switch is needed. Keep the remote URL in the local
configuration on `KIOSK_CFG`, for example:

```ini
# Local fallback and the remote source used at each boot
homepage=https://astrafoto.ru
kiosk_config=http://192.168.0.98/kiosk.conf
auto_install=no
```

When a download is accepted and the configuration loader finishes its apply
steps, it atomically saves the remote configuration under
`/var/lib/kiosk-config/last-good.json`. That directory is private to root
(`0700`); the cache file is `0600`. The effective `/etc/kiosk/config` remains
`root:kiosk 0640` so the browser and kiosk services can read it. The loader does
not write the cache to the FAT `KIOSK_CFG` partition or to a browser profile.

On an installed system, `/var/lib` resides on the persistent system disk. The
saved configuration therefore survives reboot and browser-session reset. On a
live ISO, the writable root is temporary: any cache is lost when that live
system reboots. Reinstalling and reformatting the system disk also removes the
cache; the rebuilt kiosk must obtain its first accepted remote configuration
again, or use its local fallback.

The connection timeout is 10 seconds and the complete request is bounded to
30 seconds. A timeout, connection failure, HTTP error, or rejected response
does not replace the previous cache. If writing a new cache fails, the valid
download can still be used for the current boot, but persistence of that new
configuration has not succeeded.

The cache is bound to the exact local URL. Changing that URL prevents use of
the previous URL's cache. Commenting out or removing `kiosk_config` selects
local configuration and bypasses the remote cache. The local URL is retained
in the effective configuration so installation does not lose it when copying
the configuration onto the target disk.

Remote acceptance checks cover bounded UTF-8 text (at most 1 MiB), `key=value`
structure, a nonempty `homepage`, and duplicate singleton settings. Repeated
`admin_ssh_key` entries remain supported, and unknown or planned keys remain
permitted. Empty files, HTML error pages, and malformed responses cannot
overwrite a saved configuration. This checks configuration content and loader
completion; it does not verify that a website is reachable, Wi-Fi credentials
are correct, or every configured service is healthy.

The journal reports whether the loader selected a fresh remote configuration,
the last-good cache, or local settings, without printing the remote URL or its
credentials. This remains a boot-time operation; changes on the server are not
continuously polled.

One rebuilt image containing this feature is required. Editing `kiosk.conf`
cannot add persistent fallback to an older image. The regression check for the
installed-system behavior uses the production loader with a controlled HTTP
server and verifies cache recovery across a real VM reboot:

```bash
nix build --no-link .#checks.x86_64-linux.config-cache-vm
```

## Installation

| Parameter | Values | Default | Description |
|---|---|---|---|
| `auto_install` | `yes`, `no` | `no` | Show disk installer when booting from live USB |

When `auto_install=yes` is set and the system detects it is running from a live USB stick, a browser-based installer UI is shown instead of the homepage. The installer:

1. Detects all available internal disks
2. Shows disk details (model, size, type) and warns about removable devices
3. **Requires explicit confirmation** before erasing any disk
4. Partitions the disk (EFI + root + config partition)
5. Copies the kiosk-os system to the internal disk
6. Shows real-time installation progress
7. Prompts to remove the USB stick and reboot

After installation, the system boots from the internal disk and goes directly to the configured homepage. The USB stick is no longer needed.

The config partition (`KIOSK_CFG`) on the internal disk is a separate FAT32 partition that can be mounted from another system to update the configuration.

## Administration

| Parameter | Values | Default | Description |
|---|---|---|---|
| `admin_ssh` | `yes`, `no` | `no` | Start SSH on TCP 22 when explicitly enabled with valid public keys |
| `admin_ssh_key` | SSH public key | — | Public key for the `admin` account; repeat this setting for multiple administrators |
| `admin_ssh_port` | `22` | `22` | Custom ports are not implemented; a non-22 value prevents SSH startup |
| `boot_diagnostics` | `yes`, `no` | `no` | Local `KIOSK_CFG/kiosk.conf` only: save bounded boot reports to `KIOSK_DIAGNOSTICS/boot.txt` without SSH |

For example, use one complete public key per line:

```ini
admin_ssh=yes
admin_ssh_key=ssh-ed25519 REPLACE_WITH_FIRST_PUBLIC_KEY_DATA first-admin
admin_ssh_key=ssh-ed25519 REPLACE_WITH_SECOND_PUBLIC_KEY_DATA second-admin
```

Replace the example key data with the actual contents of each administrator's
`.pub` file. Do not copy the private key. Up to 32 entries are accepted; repeated
identical keys are installed once. Every active entry must be valid. SSH remains
off if the setting is absent/disabled, no key is supplied, or any key is invalid.

These settings are read from the effective configuration after local/remote
loading. If `kiosk_config` selects a remote file or its matching last-good
cache, that configuration supplies the SSH settings and all keys. Put the SSH
settings in the remote file and reboot to apply changes. If the server is
unavailable, the cached key set remains active until a new configuration is
accepted; a reboot alone does not apply unavailable server changes. Connect as `admin`, using the
matching private key on your PC. Password and root SSH logins are disabled.
See [SSH administration](ssh-administration.md) for setup, multiple-key
management and connection troubleshooting. Older images without this fix must
be rebuilt; editing their `kiosk.conf` alone cannot add the missing service.

For a black screen when SSH is unavailable, see [Boot diagnostics](boot-diagnostics.md).
The diagnostic opt-in is local-only, even when `kiosk_config` fetches remote settings.

## USB uploads

Set `removable_devices=yes` in the effective local or remote configuration. The
headless `kiosk-usb-automount` system service polls for USB storage and mounts
supported filesystems (FAT16/FAT32, exFAT, NTFS using the kernel ntfs3 driver) at
`/run/media/kiosk/USB-<major>-<minor>`. In Chromium's file chooser, open the
`USB` link in the kiosk user's home directory (`/home/kiosk/USB`), or navigate
directly to `/run/media/kiosk`. No external file manager or desktop is needed.

Mounts are read-only (`ro,nodev,nosuid,noexec`) and accessible to the kiosk
user. Multiple drives and partitions are supported. The service detaches its
mounts after media removal, when `removable_devices=no`, or when it stops.
Filenames are exposed as UTF-8 independently of the browser UI `locale`:
FAT16/FAT32 uses `utf8=1`, while exFAT and NTFS3 use `iocharset=utf8`. This
prevents Cyrillic Unicode filenames on FAT media from becoming literal `?`
characters under the kernel's legacy default encoding. A new image containing
this fix is required; changing `locale` alone does not change mount encoding.
See [USB filename encoding](usb-filename-encoding.md) for validation and checks.

It skips disks with KIOSK_OS, KIOSK_CFG, KIOSK_ROOT or KIOSK_EFI labels,
ISO9660 filesystems, EFI partitions, non-data device mappings, or existing
mounts outside the USB directory. The live disk installer takes precedence.
This policy does not disable USB at the kernel level; keyboards and mice work
as before. Unsupported filesystems and non-USB storage are not mounted.

See [USB testing and limitations](usb-testing.md) before deploying publicly.
