# Configuration reference

This reference describes the `feat/kiosk-config-controls` build. Earlier images
do not implement all these keys. Install one updated build, then edit the
configuration and reboot to change settings.

`kiosk.conf` is UTF-8 text with one `key=value` per line. Blank lines and lines
starting with `#` are ignored. Windows CRLF is supported. Outer matching quotes
can preserve spaces in values; values are never executed as shell commands.
Inline comments are not supported because `#` may be part of a URL or password.

## Loading, validation and precedence

1. Read `kiosk.conf` from the writable `KIOSK_CFG` partition. If no file is
   present, use the shipped defaults.
2. Validate local settings and apply the local network connection. Wi-Fi setup
   therefore happens before downloading a remote file.
3. If `kiosk_config` is configured, fetch and validate that file. A successful
   remote file replaces browser, input, display and session settings; omitted
   values use defaults. It must include `homepage`.
4. Network, hostname, SSH, installation and config-source settings always remain
   local. Attempts to change them remotely are ignored with a diagnostic.
5. Apply browser policies and publish the effective settings before starting the
   kiosk session. Reboot after editing either source file. There is no periodic
   remote refresh in this update.

Unknown/unsupported keys produce warnings and are ignored. Duplicate keys,
invalid supported values, malformed lines and oversized files are rejected.
The exception is `locale`: an invalid locale logs a warning and uses English,
preserving the preceding build's behavior. Maximum source file size is 64 KiB.

An invalid local file falls back to the last validated local file or shipped
defaults. SSH and installer authorization are disabled after a local-file error;
a stale cache cannot enable them. Remote fallback can use the last validated
remote file for the **same URL**, or the local configuration. Validation confirms
syntax and supported values; it cannot prove that a Wi-Fi password, website or
server is operational.

Validated caches are root-only under `/var/lib/kiosk/config`. They survive an
installed-system reboot; the live image's writable state is temporary. Customer
browser profiles remain disposable and are not part of this cache.

## Browser and permissions

| Parameter | Values / default | Effect |
| --- | --- | --- |
| `homepage` | HTTP(S) URL; factory example otherwise | Startup page and Home button destination |
| `browser_mode` | `kiosk` (default), `fullscreen` | Chromium kiosk UI or full-screen browser mode |
| `locale` | `en_US.UTF-8` (default), `ru_RU.UTF-8` | Browser prompts, native file dialogs and kiosk controls |
| `whitelist` | Pipe-separated URL filters; empty by default | Navigation allowlist; an empty list permits unrestricted website navigation |
| `popup_whitelist` | Pipe-separated HTTP(S) origins; empty | Sites allowed to open pop-ups |
| `notifications` | `no` (default), `yes` | Deny notification permission, or grant it by managed policy |
| `notifications_whitelist` | Pipe-separated HTTP(S) origins; empty | Notification permission exceptions, granted by policy |
| `camera` | `no` (default), `yes` | Deny camera access, or permit the browser to ask |
| `camera_whitelist` | Pipe-separated HTTP(S) origins; empty | Camera permission granted without asking for these sites |
| `microphone` | `no` (default), `yes` | Deny microphone access, or permit the browser to ask |
| `microphone_whitelist` | Pipe-separated HTTP(S) origins; empty | Microphone permission granted without asking for these sites |
| `sound` | `yes` (default), `no` | Allow browser audio or launch Chromium muted |
| `wallpaper` | HTTP(S) image URL; empty | Background behind the browser, usually visible during startup/recovery |

Pop-up exceptions name the **originating page**, not only the new window's
destination. For example:

```ini
homepage=https://astrafoto.ru
whitelist=https://astrafoto.ru|https://oauth.vk.ru|https://login.vk.ru
popup_whitelist=https://astrafoto.ru
```

This example is illustrative; keep all service domains required by your actual
application in the navigation allowlist. Permission exceptions accept explicit
HTTP(S) origins, optionally a `[*.]` hostname, without paths or query strings.
They do not grant permission to navigate outside `whitelist`.

The locale does not translate website content. Chromium's native translation
feature remains disabled. The Home button navigates within the current session;
it does not clear an order. Use Finish session or close the final browser window
to start a fresh customer session.

Chromium runs in forced Incognito with a new private profile for every customer
session. Managed notification permission can be configured, but visible system
notifications also depend on a notification backend; this kiosk does not provide
a desktop notification tray. Camera and microphone allowlists grant access
without an extra browser prompt, so configure only the required application.

## Keyboard, cursor and session controls

| Parameter | Values / default | Effect |
| --- | --- | --- |
| `primary_keyboard_layout` | Packaged XKB layout, default `ru` | Initial layout for each fresh browser session |
| `secondary_keyboard_layout` | Packaged XKB layout, default `us`; empty allowed | Second layout; empty selects one layout only |
| `keyboard_switch` | `win_space` (default), `alt_shift`, `ctrl_shift` | Layout-switch shortcut |
| `hide_mouse` | Seconds, `0`–`3600`; default `0` | Hide pointer after idle time; `0` disables hiding |
| `end_session_button` | `yes` (default), `no` | Show the native Finish session button |
| `session_idle` | Minutes, `0`–`10080`; default `0` | Input inactivity before the session-reset warning; `0` disables it |
| `session_warning` | Seconds, `5`–`600`; default `60` | Additional time to continue before an idle reset |

```ini
primary_keyboard_layout=ru
secondary_keyboard_layout=us
keyboard_switch=win_space
end_session_button=yes
session_idle=15
session_warning=60
hide_mouse=5
```

Finish session asks for confirmation, ends the browser process group, clears its
private profile and reopens the configured homepage. The labels follow `locale`.
Closing the final browser window also starts a fresh profile automatically.
Closing a single tab while another browser window remains open does not end the
whole session.

With `session_idle=15`, the warning appears after 15 minutes without keyboard,
mouse or touch input. After another 60 seconds, the browser session resets.
Continue or real input cancels the warning. **This timer measures input, not
network uploads or unsaved website work.** Choose a suitable interval for large
photo uploads, or leave `session_idle=0` and use the explicit Finish button.

The compositor remains running between browser sessions, so automatic browser
resets do not continually restart the display-idle clock. The kiosk uses a
restricted Sway configuration to provide these native controls, with no desktop
bar, terminal launcher, workspace shortcuts or virtual-terminal switch bindings.
The historical service name `cage-tty1.service` is retained for compatibility.

## Display hours, screen sleep and reboot

| Parameter | Values / default | Effect |
| --- | --- | --- |
| `dpms_idle` | Minutes, `0`–`10080`; default `0` | Screen sleep after input inactivity; `0` disables it |
| `display_on` | `HH:MM`; empty | Daily start of display operating hours |
| `display_off` | `HH:MM`; empty | Daily end of display operating hours |
| `reboot_at` | `HH:MM`; empty | Daily system reboot time |
| `timezone` | Installed IANA zone; default `Europe/Berlin` | Timezone for the system and schedules |

```ini
timezone=Asia/Vladivostok
dpms_idle=20
display_on=09:00
display_off=21:00
# reboot_at=04:00
```

Set both display times or leave both empty. They must differ; overnight ranges
such as 21:00–09:00 are supported. Outside operating hours the display stays off
even after input. During opening hours, input wakes an idle-sleeping display.
An idle warning can wake the display during opening hours so the customer can
continue. Display power control does not alter website width, zoom or resolution.

Screen sleep does not itself erase the browser session. Daily reboot closes all
work at the configured time, so schedule it outside customer hours. A missed
reboot time is not replayed at the next boot. These settings do not power on a
fully shut-down computer.

The installer disables the customer session controls and idle/display actions.
Scheduled reboot is also blocked while installer mode or an installation marker
is active, to avoid interrupting disk installation.

## Network and device name — local file only

| Parameter | Values / default | Effect |
| --- | --- | --- |
| `connection` | `wired` (default), `wifi` | Connection type |
| `network_interface` | Interface name; empty | Explicit adapter; otherwise select deterministically from the matching type |
| `dhcp` | `yes` (default), `no` | Automatic or static IPv4 addressing |
| `ip` | IPv4 address; empty | Required when `dhcp=no` |
| `netmask` | IPv4 subnet mask/prefix; default `255.255.255.0` | Static subnet |
| `gateway` | IPv4 address; empty | Optional static gateway in that subnet |
| `dns` | IP addresses separated by pipes, commas or spaces; empty | Override automatic DNS; supports IPv4/IPv6 resolver addresses |
| `wifi_ssid` | 1–32 UTF-8 bytes; empty | Required for Wi-Fi |
| `wifi_security` | `wpa-psk` (default), `open` | Personal WPA/WPA2 connection or an open network |
| `wifi_password` | 8–63 UTF-8 bytes or 64 hexadecimal digits; empty | Required for `wpa-psk`; omit for `open` |
| `hostname` | One DNS label, 1–63 characters; default `kiosk` | Machine name, also used in DHCP |

```ini
connection=wired
network_interface=enp1s0
dhcp=no
ip=192.168.0.50
netmask=255.255.255.0
gateway=192.168.0.1
dns=192.168.0.1|1.1.1.1
hostname=photo-kiosk-01
```

Replace the example interface and addresses with the actual network values.
IPv6 autoconfiguration remains enabled; `dhcp` controls IPv4. NetworkManager
runs without a desktop applet. Its runtime connection file is root-only and
Wi-Fi passwords are not placed in process arguments. Wi-Fi setup is completed
or times out before a remote configuration fetch is attempted.

## SSH maintenance — local file only

| Parameter | Values / default | Effect |
| --- | --- | --- |
| `admin_ssh` | `no` (default), `yes` | Start the maintenance SSH service only with a valid local public key |
| `admin_ssh_key` | One supported SSH public key; empty | Required when SSH is enabled |
| `admin_ssh_port` | `1`–`65535`; default `22` | SSH port opened only while authorized |

Supply an actual public key, not a private key or the placeholder below:

```ini
admin_ssh=yes
admin_ssh_key=ssh-ed25519 REPLACE_WITH_YOUR_PUBLIC_KEY
admin_ssh_port=22
```

Connect as `admin`. Password authentication, root login and forwarding are
disabled. The account can read logs and use these maintenance commands:

```sh
kiosk-admin status
kiosk-admin logs
kiosk-admin restart-session
kiosk-admin reboot
kiosk-config-loader --report
```

The account has no general root shell or sudo. The kiosk customer account
cannot use the maintenance permissions. Disabling SSH stops the daemon and
existing sessions and removes its firewall allowance. A remote configuration
cannot enable SSH or replace its key.

## Diagnostics and remote fallback — local file only

| Parameter | Values / default | Effect |
| --- | --- | --- |
| `kiosk_config` | HTTP(S) URL; empty | Fetch remote settings once at boot |
| `config_fallback` | `last_good` (default), `local` | Use a validated cache for the same URL or the local settings if remote fetch/validation fails |
| `config_log` | `errors` (default), `info` | Warnings/errors only, or also redacted effective values and sources |

From a development checkout, validate a file without applying it:

```sh
PYTHONPATH=scripts python3 scripts/kiosk-config-loader.py --check /path/to/kiosk.conf
```

On the updated kiosk, use `kiosk-config-loader --check /path/to/kiosk.conf` or
`kiosk-config-loader --report`. The report identifies the source of each value
and whether network, system and browser-policy application succeeded. Wi-Fi
passwords, remote URLs and administrator public-key values are redacted.

The public effective settings are `/run/kiosk/effective.json`; the diagnostic
report is `/run/kiosk/config-report.json`. Root-only `/run/kiosk/private.json`
contains fields required by system configuration. `/etc/kiosk/config` remains
a sanitized compatibility file for the USB and installer gates.

## USB and installation

`removable_devices=yes` (default) mounts supported customer FAT/exFAT/NTFS USB
storage read-only. `no` disables mounting; keyboards and mice still work. Open
the `USB` shortcut in the native file chooser to select files. The original
files are never deleted by a session reset. Automatic reset on USB removal was
not selected and is not included.

`auto_install=yes` is local-only and opens the installer UI on live media. It
does not authorize unattended disk erasure: the installer still asks the
operator to choose and confirm a target. Installer mode uses a narrow policy
allowing only its local page/API. Skipping it restores customer policies,
removes the override, restarts the browser session and stops the installer API.

During installation, a root-only complete configuration is copied to the
target's `KIOSK_CFG` partition so local Wi-Fi/SSH values are retained. The copied
file sets `auto_install=no` for subsequent boots. An updated live USB does not
automatically upgrade an older installation on the internal drive.

## Unsupported legacy keys

`disable_navigation_bar`, `disable_address_bar`, `right_mouse_click`,
`shutdown_menu`, `scheduled_action` and `allow_popup_windows` are not implemented
by this build. They produce a warning instead of silently appearing to work.
Use `browser_mode`, the dedicated time settings and `popup_whitelist` where
applicable. `auto-install` is accepted as a deprecated alias for `auto_install`.

See `configs/full.conf` for all supported settings and `configs/photo-kiosk.conf`
for an optional AstraFoto example. Neither an example file nor a new line in an
old image installs the new runtime code; boot the updated build first.
