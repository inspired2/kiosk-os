# kiosk-os

**Open-source kiosk operating system built on NixOS.**

Turn any x86 PC into a locked-down web kiosk in under 5 minutes. Boot from USB, show a fullscreen browser, manage everything via a simple config file. No setup wizards, no login screens, no bloat.

## Why?

Existing kiosk solutions like [Porteus Kiosk](https://porteus-kiosk.org/) have moved to paid subscription models. **kiosk-os** is a free, open-source alternative that gives you full control over your kiosk fleet.

## Features

- **Zero-config boot** — Flash USB, plug in, power on, done
- **Remote configuration** — Manage all kiosks from a single config URL
- **WiFi & Ethernet** — Automatic network setup via config
- **Domain whitelist** — Restrict browser to approved domains only
- **Session auto-reset** — Browser resets after configurable idle time
- **Display power management** — Screen turns off after inactivity, instant wake on touch
- **USB lockdown** — Block mass storage devices (keyboards/mice still work)
- **Custom wallpaper** — Boot splash and background from URL
- **Silent boot** — No GRUB menu, no kernel messages, just your logo
- **SSH admin access** — Opt-in public-key login; multiple administrator keys
- **Automatic security updates** — NixOS handles updates declaratively
- **Fully reproducible** — Same config always builds the exact same image

## Tech Stack

| Component | Choice |
|---|---|
| Base OS | [NixOS](https://nixos.org) |
| Display Server | [Cage](https://github.com/cage-kiosk/cage) (Wayland) |
| Browser | [Chromium](https://www.chromium.org/) (kiosk mode) |
| Boot Splash | [Plymouth](https://www.freedesktop.org/wiki/Software/Plymouth/) |
| Wallpaper | [swaybg](https://github.com/swaywm/swaybg) |

## Quick Start

### 1. Download

Grab the latest ISO from the [Releases](../../releases) page.

### 2. Create a config file

```ini
homepage=https://your-webapp.com
connection=wired
dhcp=yes
timezone=Europe/Berlin
```

See [configs/full.conf](configs/full.conf) for all available options.

### 3. Flash to USB

```bash
sudo dd if=kiosk-os.iso of=/dev/sdX bs=4M status=progress
sync
```

Use the whole USB device for `/dev/sdX`; this overwrites its contents. Images
built from this USB variant include a 64 MiB FAT32 partition labeled
`KIOSK_CFG`. Reconnect the drive after flashing and edit `kiosk.conf` at the
root of that partition, then safely eject. The initial file enables USB file
uploads and keeps automatic disk installation disabled (`auto_install=no`).
Set its `homepage` to your application before booting.

### 4. Boot

Plug the USB stick into your kiosk PC, power on. That's it.

## Configuration

kiosk-os uses a simple `key=value` config format. The config can be:

- **On the USB stick** (`KIOSK_CFG/kiosk.conf`, created when building the ISO)
- **Fetched from a URL** on every boot (for fleet management)

```ini
# Network
connection=wifi
wifi_ssid=OfficeWiFi
wifi_password=Secret123

# Browser
homepage=https://app.example.com
whitelist=app.example.com|cdn.example.com

# Security
disable_navigation_bar=yes
removable_devices=no

# Power
session_idle=10
dpms_idle=60
```

Full parameter reference: [docs/configuration.md](docs/configuration.md)

For SSH, set `admin_ssh=yes` and add a complete `admin_ssh_key=` line for each
administrator in the effective configuration, then reboot. Connect as `admin`
on port 22 using the matching private key. See
[SSH administration](docs/ssh-administration.md) for setup and troubleshooting.

## Building from Source

Requires [Nix](https://nixos.org/download.html) with flakes enabled.

```bash
git clone https://github.com/lennart-kleymann/kiosk-os.git
cd kiosk-os
nix build .#iso
```

The ISO will be at `result/iso/kiosk-os.iso`.

For testing in a VM (e.g., QEMU, UTM, VirtualBox):

```bash
qemu-system-x86_64 -cdrom result/iso/kiosk-os.iso -m 2G -enable-kvm
```

## Project Structure

```
modules/          NixOS modules (core system configuration)
scripts/          Runtime scripts (config parser, idle watcher, health check)
wizard/           Setup wizard (planned)
configs/          Example configuration files
docs/             Documentation
assets/           Splash screen, default wallpaper, error page
tests/            Automated tests
```

## Migrating from Porteus Kiosk

kiosk-os uses a configuration format compatible with Porteus Kiosk. Most parameters work the same way. See [docs/migration-porteus.md](docs/migration-porteus.md) for a detailed migration guide.

## Contributing

Contributions are welcome! Please read [CONTRIBUTING.md](CONTRIBUTING.md) for commit conventions, branch naming, and MR guidelines.

## License

[AGPL-3.0](LICENSE)

### USB automount (feature branch)

Enable `removable_devices=yes` for read-only customer USB mounts. See [USB testing](docs/usb-testing.md) for build, configuration and limitations.

The `feat/usb-only-picker` branch opens a dedicated USB-only upload picker with
Russian/English labels, multiple-file selection, photo thumbnails and a larger
selected-photo preview. Home and system-root locations are hidden. See
[USB-only picker](docs/usb-only-picker.md) for its scope, build
instructions and kiosk acceptance checks.

Closing the last browser window restarts the homepage with a fresh temporary
browser profile. Russian and English keyboard layouts are available with
**Win + Space** switching; each new Cage session starts in Russian. See
[Browser session reset](docs/browser-session-reset.md) for deployment and
photo-selection and keyboard acceptance checks.

The browser Home button returns to the effective configured `homepage`.
Chromium's built-in translation prompts are disabled. See
[Browser configuration](docs/configuration.md#browser) for the navigation behavior.
