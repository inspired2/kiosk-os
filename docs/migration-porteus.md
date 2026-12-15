# Migrating an existing kiosk configuration

kiosk-os uses a familiar `key=value` file, but the configurable-controls build is
not a drop-in implementation of every Porteus Kiosk option. The authoritative
list is [configuration.md](configuration.md). Unknown or unsupported keys produce
a diagnostic and are ignored; malformed supported values reject the file.

## Mapping settings

| Existing setting | Current kiosk-os setting | Migration detail |
| --- | --- | --- |
| `homepage` | `homepage` | HTTP(S) URL; also drives the Home button |
| `kiosk_config` | `kiosk_config` | Local-only boot-time remote source; no periodic refresh |
| Wired/Wi-Fi and DHCP | `connection`, `dhcp`, network keys | Must remain in the local file so networking works before remote fetch |
| Navigation/address-bar flags | `browser_mode` | Choose `kiosk` or `fullscreen`; separate bar flags are unsupported |
| `wallpaper` | `wallpaper` | Background image URL |
| Keyboard layout | `primary_keyboard_layout`, `secondary_keyboard_layout`, `keyboard_switch` | Packaged XKB names, with `us` for English |
| `timezone` | `timezone` | Valid installed IANA timezone |
| General scheduled command | `display_on`, `display_off`, `reboot_at` | Dedicated validated times; no arbitrary commands |
| General pop-up flag | `popup_whitelist` | Explicit originating website origins |
| `auto-install` | `auto_install` | Deprecated hyphenated alias warns; local-only and still requires installer confirmation |
| Wake-on-LAN, arbitrary components or Firefox selection | — | Not implemented by this build |

## Migration steps

1. Start with `configs/full.conf` or an appropriate smaller example, and transfer
   only supported settings. Keep network credentials and optional SSH authorization
   local. Keep a copy of the old configuration.
2. Validate it without applying anything:

   ```sh
   PYTHONPATH=scripts python3 scripts/kiosk-config-loader.py --check /path/to/kiosk.conf
   ```

3. Build the updated image, write it to test media and place the file at
   `KIOSK_CFG/kiosk.conf`. Flashing overwrites the selected device.
4. Boot and inspect `kiosk-config-loader --report` through an authorized maintenance
   session if necessary. Check navigation, file uploads, clean-session resets,
   keyboard switching and any enabled timers on the actual hardware.

A remote file supplies browser/session/display settings as a whole; omitted
settings return to defaults. It does not merge arbitrary old remote values into
the local configuration. Network, hostname, SSH and installation authorization
remain local.

This build uses NixOS, Chromium and a restricted Sway compositor. Operating-system
updates require building and deploying an updated system; editing `kiosk.conf`
alone does not install new runtime code. The built-in disk installer erases its
explicitly selected target and is not an in-place updater.
