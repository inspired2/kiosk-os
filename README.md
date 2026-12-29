# kiosk-os

**Open-source kiosk operating system built on NixOS.**

**Version 2.1.1** is maintained on `main` and released as the `v2.1.1` tag.
See the [release notes](docs/releases/v2.1.1.md) and
[release procedure](docs/releasing.md).

The `fix/admin-sudo` branch prepares the **v2.1.2 image update**, adding
passwordless root maintenance for the SSH administrator. See the
[update notes](docs/releases/v2.1.2.md) and
[SSH maintenance instructions](docs/ssh-administration.md#root-maintenance-with-sudo-v212-and-later).

This release adds persistent last-good remote configuration on installed kiosks.
It retains the pinned NixOS 26.11 base and the browser startup, hardware firmware
and configuration fixes validated during the upgrade.
See the [upgrade and hardware validation guide](docs/nixos-26.11-upgrade.md)
for the dependency versions, validation evidence and remaining limitations.

Boot a compatible x86-64 PC from USB into a fullscreen web kiosk, managed through a simple config file.

## Why?

Existing kiosk solutions like [Porteus Kiosk](https://porteus-kiosk.org/) have moved to paid subscription models. **kiosk-os** is a free, open-source alternative that gives you full control over your kiosk fleet.

## Features

- **Zero-config boot** — Flash USB, plug in, power on, done
- **Remote configuration** — Manage all kiosks from a single config URL; installed kiosks retain the last good settings across reboots when the server is unavailable
- **WiFi & Ethernet** — Automatic network setup via config
- **Domain whitelist** — Restrict browser to approved domains only
- **Session reset** — Closing the last browser window opens the homepage with a fresh temporary profile
- **Russian and English** — Configurable interface locale and Win+Space keyboard switching
- **Read-only USB uploads** — Automatically mount customer FAT/exFAT/NTFS drives, including UTF-8 filenames
- **USB-only file picker** — Select files from mounted customer drives without Home or filesystem-root locations
- **Photo previews** — Image thumbnails and a larger preview of the selected photo
- **USB upload control** — Enable or disable customer-drive automount while retaining keyboard and mouse support
- **Custom wallpaper** — Boot splash and background from URL
- **Silent boot** — No GRUB menu, no kernel messages, just your logo
- **SSH admin access** — Opt-in public-key login; multiple administrator keys
- **Pinned builds** — The Nix flake locks the build dependencies; updates require rebuilding the image

## Tech Stack

| Component | Choice |
|---|---|
| Base OS | [NixOS 26.11](https://nixos.org) |
| Display Server | [Cage](https://github.com/cage-kiosk/cage) (Wayland) |
| Browser | [Chromium](https://www.chromium.org/) (kiosk mode) |
| Boot Splash | [Plymouth](https://www.freedesktop.org/wiki/Software/Plymouth/) |
| Wallpaper | [swaybg](https://github.com/swaywm/swaybg) |

## Quick Start

### 1. Download

Download `kiosk-os-v2.1.1-x86_64.iso` and `SHA256SUMS` from the
[v2.1.1 release](https://github.com/inspired2/kiosk-os/releases/tag/v2.1.1).
The release and assets appear after the tag's Build ISO workflow succeeds.

Verify both files in the same directory:

```bash
sha256sum --check SHA256SUMS
```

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
sudo dd if=kiosk-os-v2.1.1-x86_64.iso of=/dev/sdX bs=4M status=progress
sync
```

Use the whole USB device for `/dev/sdX`; this overwrites its contents. The release
image includes a 64 MiB FAT32 partition labeled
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

With `kiosk_config` set locally, an installed kiosk saves each accepted remote
configuration after applying it. If a later fetch fails or returns invalid data,
it uses the saved settings for the same URL. Without a usable cache, it falls
back to the local configuration. Live USB sessions do not retain this cache
across reboots. See the [configuration reference](docs/configuration.md).

```ini
# Network
connection=wifi
wifi_ssid=OfficeWiFi
wifi_password=Secret123

# Browser
homepage=https://app.example.com
whitelist=app.example.com|cdn.example.com
browser_mode=kiosk

# Security
removable_devices=no

# Language
locale=ru_RU.UTF-8
```

Full parameter reference: [docs/configuration.md](docs/configuration.md)

For SSH, set `admin_ssh=yes` and add a complete `admin_ssh_key=` line for each
administrator in the effective configuration, then reboot. Connect as `admin`
on port 22 using the matching private key. See
[SSH administration](docs/ssh-administration.md) for setup and troubleshooting.

## Building from Source

Requires [Nix](https://nixos.org/download.html) with flakes enabled.

```bash
git clone https://github.com/inspired2/kiosk-os.git
cd kiosk-os
git switch --detach v2.1.1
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

### USB automount and browser behavior

Enable `removable_devices=yes` for read-only customer USB mounts. See [USB testing](docs/usb-testing.md) for build, configuration and limitations.

The browser opens a dedicated USB-only upload picker with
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
