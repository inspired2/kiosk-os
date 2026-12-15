# Architecture

This document describes the configurable-controls build for both live USB and
internal-drive installations. The system starts a browser session directly on
tty1. A restricted Wayland compositor also hosts trusted native session controls.

## Boot and configuration

After the kernel and boot splash, systemd starts NetworkManager and the firewall.
`kiosk-config-fetcher.service` validates the local file from `KIOSK_CFG`, applies
local networking, and optionally fetches remote browser/session settings. It
publishes typed settings and Chromium policy before the browser can start.

```mermaid
flowchart TD
  A[Local configuration] --> B[Validation and network setup]
  B --> C{Remote URL configured?}
  C -->|Yes| D[Fetch and validate remote settings]
  C -->|No| E[Apply effective settings]
  D -->|Valid file or validated fallback| E
  E --> F[Installer gate and reboot schedule]
  F --> G[Restricted Sway session]
  G --> H[Native controls and disposable Chromium]
```

Remote files cannot change network, hostname, SSH, installation authorization or
the configuration source. Invalid local settings use a validated local cache or
factory defaults, with SSH and installation authorization disabled. A remote
failure can fall back to a cache associated with the same URL or to local settings.
See [configuration.md](configuration.md) for the exact rules.

The cache means **last validated**, not proof that the network or website works.
Application errors are reported separately. Failure to install the managed
browser policy fails the config service and prevents browser startup.

## Runtime components

| Component | Responsibility |
| --- | --- |
| `kiosk-config-loader` | Parse and validate configuration, network bootstrap, remote fetch, fallback and diagnostics |
| `kiosk-system-settings` | NetworkManager profiles, hostname, timezone and the locally authorized SSH/firewall gate |
| `kiosk-browser-policy` | Atomically generate one Chromium managed-policy file from the effective settings |
| `cage-tty1.service` | Own the compositor, private session runtime and all child processes |
| `kiosk-session-ui` | Native Finish/Continue controls, browser process-group lifetime, input-idle warning and display power |
| `swayidle` | Report actual compositor input inactivity to the supervisor |
| `kiosk-power-schedule.service` | Install or remove the configured daily reboot timer |
| USB service | Mount permitted customer drives read-only and maintain the file-picker shortcut |
| Installer gate/API | Expose the local installer only when locally authorized; copy complete configuration to the target |

## Compositor and customer sessions

The historical `cage-tty1.service` name remains for compatibility. Its compositor
is now Sway, using a generated configuration with no system/user desktop config
includes, bar, terminal launcher, workspace shortcuts or compositor-exit shortcut.
Xwayland is disabled. Browser and native chooser windows are forced fullscreen;
native session controls use the overlay layer. Ctrl+Alt+function-key VT switching
is explicitly blocked.

The supervisor remains alive between customer sessions. Every Chromium launch
gets a new private directory under `/run/kiosk-session`, including its profile,
cache and XDG data. Managed policy forces Incognito. Closing the final browser
window, confirming Finish session, or allowing an idle countdown to expire ends
the browser process group, removes its private directory and opens the homepage
with a new profile. The primary keyboard layout is restored at each launch.

Keeping the compositor alive preserves the independent display-idle clock. An
automatic browser reset therefore does not keep postponing screen sleep. If the
supervisor fails, its wrapper exits the compositor and systemd restarts the entire
service. Systemd also owns final process-group and runtime-directory cleanup.

Home navigation retains the current customer session. A reset clears browser
storage; it cannot erase files or account-owned projects held by a website.

## Display and maintenance timing

The native supervisor knows the actual Wayland and Sway IPC environment. It uses
Sway output power commands for DPMS and display opening hours. Outside configured
hours, input does not turn the display on. During opening hours, input or an idle
warning can wake it. Layout width, browser zoom and screen resolution are unchanged.

The root schedule helper writes a daily systemd timer with the selected timezone,
no random delay and `Persistent=false`. Missed reboot times are not replayed.
Installer mode suppresses customer controls and display/idle actions; scheduled
reboot also checks the installer override and active-install marker.

## Configuration and privilege boundaries

| Location | Access and purpose |
| --- | --- |
| `KIOSK_CFG/kiosk.conf` | Operator-maintained local configuration; may contain Wi-Fi credentials |
| `/run/kiosk/effective.json` | Public validated operational settings, without private values |
| `/etc/kiosk/config` | Sanitized compatibility text for existing USB and installer gates |
| `/run/kiosk/config-report.json` | Redacted values, sources, warnings and application status |
| `/run/kiosk/private.json` | Root-only full effective settings for system helpers |
| `/run/kiosk/install.conf` | Root-only complete target configuration with `auto_install=no` |
| `/var/lib/kiosk/config` | Root-only validated fallback caches; temporary on live media |
| `/run/kiosk-session` | Kiosk-owned private runtime; removed when the session service stops |

The kiosk account has no sudo, desktop launcher or network-management permission.
Optional SSH uses a separate `admin` account with a locally supplied public key.
It can read logs, restart the kiosk service and request a normal reboot; it has
no general sudo or root shell. Password/root SSH login and forwarding are disabled.
The firewall only exposes the selected SSH port while the root-owned local
authorization marker exists.

Chromium policies control navigation, Home, translation, pop-ups, permissions,
downloads, extensions and developer tools. Empty `whitelist` explicitly permits
unrestricted navigation, so deployments that require one application must supply
its required domains. USB uploads remain read-only; disabling USB access disables
automounting while retaining ordinary input devices.

## Nix modules and verification

| Module | Responsibility |
| --- | --- |
| `boot.nix`, `display.nix` | Boot behavior, graphics, fonts and background assets |
| `kiosk.nix` | Restricted compositor, Chromium launcher, native controls and user/service setup |
| `config-fetcher.nix` | Packaged validator/loader and boot ordering |
| `networking.nix` | NetworkManager and packaged system-settings helper |
| `security.nix` | Managed browser policy, console restrictions and USB integration |
| `power.nix` | Daily reboot scheduling; idle/display control runs inside the session |
| `admin.nix` | Conditional SSH, firewall gate and scoped maintenance permissions |
| `installer.nix` | Explicit live-media installation gate and API |

Python tests cover configuration validation/fallback, private data handling,
policy generation, browser lifetime, schedules, installer integration and existing
USB behavior. Nix evaluation and component builds verify both live and installed
configurations. Native GTK interaction, graphics hardware, USB devices and website
uploads still require acceptance testing on the target kiosk.
