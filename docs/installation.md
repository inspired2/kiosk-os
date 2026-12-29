# Installation

## Requirements

- A USB stick (4 GB minimum, 8 GB recommended)
- An x86_64 PC (Intel or AMD) for the kiosk
- Network connection (Ethernet or WiFi)

## Quick Start

### 1. Download the ISO

Download `kiosk-os-v2.1.1-x86_64.iso` and `SHA256SUMS` from the
[v2.1.1 release](https://github.com/inspired2/kiosk-os/releases/tag/v2.1.1).
The assets are published after the tag's Build ISO workflow succeeds.

Verify the two downloaded files in the same directory before flashing:

```bash
sha256sum --check SHA256SUMS
```

### 2. Flash to USB

**Linux / macOS:**
```bash
sudo dd if=kiosk-os-v2.1.1-x86_64.iso of=/dev/sdX bs=4M status=progress
sync
```

Replace `/dev/sdX` with your USB stick device. Use `lsblk` (Linux) or `diskutil list` (macOS) to find it.

**Windows:**

Use [Rufus](https://rufus.ie/) or [balenaEtcher](https://etcher.balena.io/):
1. Select `kiosk-os-v2.1.1-x86_64.iso`
2. Select your USB stick
3. Click "Flash"

### 3. Create a config file

Create a text file (e.g., `kiosk.conf`) with your settings:

```ini
homepage=https://your-webapp.com
connection=wired
dhcp=yes
timezone=Europe/Berlin
```

See [configuration.md](configuration.md) for all available parameters.

### 4. Edit the config on the USB stick

The release image includes a 64 MiB
FAT32 partition labeled **`KIOSK_CFG`**. After flashing the entire USB device,
unplug and reconnect it so the host rereads its partition table. Open
`KIOSK_CFG` and edit the existing **`kiosk.conf`** in its root directory.
The label is `KIOSK_CFG`, not `KIOSK_CONF`.

The USB image starts with `browser_mode=kiosk`, `removable_devices=yes` and
`auto_install=no`. Change the homepage and network settings for your kiosk;
keep these three settings for the live USB upload scenario. Safely eject the
drive after editing.

Older images did not contain this partition: `dd` copies the image's existing
partition layout and cannot add it. Rebuild and flash the corrected image.
The ISO9660 system filesystem remains read-only; edit the separate FAT32
configuration partition. When using Rufus, select **DD image mode** so the
partition layout is copied intact.

Alternatively, host the config on a web server and set
`kiosk_config=https://your-server.com/kiosk.conf` in the local file. The kiosk
fetches it on every boot. Remote settings replace ordinary local settings;
`kiosk_config`, `auto_install`, and `boot_diagnostics` remain locally controlled.
Include `homepage`,
`browser_mode=kiosk` and `removable_devices=yes` in the remote file too.

### 5. Boot

1. Plug the USB stick into your kiosk PC
2. Set the BIOS to boot from USB (usually F12 or DEL during startup)
3. The kiosk boots directly into the fullscreen browser

## Installing to Internal Disk

By default, kiosk-os runs as a live system from the USB stick. To install it permanently to the internal disk:

1. Add `auto_install=yes` to your config file
2. Boot from USB
3. The installer UI appears in the browser instead of the homepage
4. Select the target disk — the installer shows all detected disks with model, size, and type
5. **Confirm** that you want to erase the selected disk (all data will be permanently deleted)
6. Wait for the installation to complete (progress is shown in the browser)
7. Remove the USB stick and reboot

After installation, the kiosk boots directly from the internal disk. The USB stick is only needed once.

### Updating the config after disk installation

The internal disk has a separate FAT32 partition labeled `KIOSK_CFG`. To update the config:

- **Remote config (recommended):** Set `kiosk_config=https://...` and update the file on your server
- **Manual:** Boot from another USB/system, mount the `KIOSK_CFG` partition, edit `kiosk.conf`

The installed system keeps the last accepted remote configuration across
reboots. If the server is unavailable or returns invalid data, the saved
configuration for the same URL is used. Without a usable cache, the kiosk uses
its local configuration. Boot once with the server available after installation
to establish this cache; reinstalling or formatting the system removes it.
Removing `kiosk_config` selects the local file, and changing the URL prevents
the previous URL's cache from being used. See [configuration](configuration.md).

## Updating the Config (USB Live)

### Remote config (recommended for multiple kiosks)

If you use `kiosk_config=https://...`, simply update the file on your web server. The kiosk fetches the latest config on every boot.

### Local config

Re-mount the USB stick on another PC, edit `kiosk.conf` on the `KIOSK_CFG` partition, plug it back in, and reboot the kiosk.

## Troubleshooting

### Kiosk shows "Service Unavailable"

The configured homepage is not reachable. Check:
- Network cable is connected
- WiFi credentials are correct
- The web server is running
- The URL in the config is correct

The kiosk retries automatically every 30 seconds.

### No display output

- Ensure the PC supports UEFI boot
- Try a different video output (HDMI, DisplayPort)
- Check BIOS settings: enable UEFI, disable Secure Boot

### WiFi not connecting

- Verify `wifi_ssid` and `wifi_password` in the config
- Ensure the WiFi network is 2.4 GHz or 5 GHz (not WiFi 6E only)
- Check if the WiFi adapter is supported (most Intel, Realtek, Broadcom adapters work)
