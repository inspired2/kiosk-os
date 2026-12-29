{ config, lib, pkgs, ... }:

let
  configFetcherScript = pkgs.writeShellScript "kiosk-config-fetcher" ''
    set -euo pipefail
    export PATH="/run/current-system/sw/bin:$PATH"

    CONFIG_DIR="/etc/kiosk"
    CONFIG_FILE="$CONFIG_DIR/config"
    CACHE_DIR="/var/lib/kiosk-config"
    PENDING_CONFIG="/run/kiosk-config/pending.json"
    USB_CONFIG_FILE=""
    USB_CONFIG_MOUNT_USED="no"

    cleanup() {
      rm -f "$PENDING_CONFIG" 2>/dev/null || true
      if [ "$USB_CONFIG_MOUNT_USED" = "yes" ]; then
        umount /mnt/kiosk-cfg 2>/dev/null || true
      fi
    }
    trap cleanup EXIT

    # 1. Check for config on USB partition labeled KIOSK_CFG
    # Optional diagnostics owns a writable mount. Use its private, exact-byte
    # local snapshot instead of attempting a conflicting read-only block mount.
    # The snapshot survives capture cleanup until reboot, including when
    # network-online delays this service beyond the diagnostic capture window.
    if [ -f /run/kiosk-boot-diagnostics/enabled ] && \
       [ -f /run/kiosk-boot-diagnostics/local-config ]; then
      USB_CONFIG_FILE="/run/kiosk-boot-diagnostics/local-config"
      echo "[kiosk-config] Using local configuration snapshot"
    elif [ -b /dev/disk/by-label/KIOSK_CFG ]; then
      mkdir -p /mnt/kiosk-cfg
      if mount -o ro /dev/disk/by-label/KIOSK_CFG /mnt/kiosk-cfg 2>/dev/null; then
        USB_CONFIG_MOUNT_USED="yes"
      fi
      if [ -f /mnt/kiosk-cfg/kiosk.conf ]; then
        USB_CONFIG_FILE="/mnt/kiosk-cfg/kiosk.conf"
        echo "[kiosk-config] Found config on USB partition"
      fi
    fi

    # 2. Use USB config, or fall back to default
    if [ -n "$USB_CONFIG_FILE" ]; then
      cp "$USB_CONFIG_FILE" "$CONFIG_FILE"
      echo "[kiosk-config] Loaded config from USB"
    elif [ ! -f "$CONFIG_FILE" ] && [ -f /etc/kiosk/default.conf ]; then
      cp /etc/kiosk/default.conf "$CONFIG_FILE"
      echo "[kiosk-config] Using default config"
    fi

    # 3. Preserve local-only settings before remote override
    LOCAL_AUTO_INSTALL=""
    if [ -f "$CONFIG_FILE" ]; then
      LOCAL_AUTO_INSTALL=$(grep -E "^auto_install=" "$CONFIG_FILE" | cut -d'=' -f2- | xargs || echo "")
    fi

    # 4. Select fresh remote settings, a matching last-good copy, or local.
    # /var/lib persists on an installed root and is temporary on a live ISO.
    # Staging is separate from committing so a failed apply cannot replace it.
    if [ -f "$CONFIG_FILE" ]; then
      ${pkgs.python3}/bin/python3 ${../scripts/kiosk-config-cache.py} select \
        --config "$CONFIG_FILE" --curl ${pkgs.curl}/bin/curl \
        --cache-dir "$CACHE_DIR" --pending "$PENDING_CONFIG"
    fi

    # 5. Restore local auto_install setting
    if [ -n "$LOCAL_AUTO_INSTALL" ]; then
      # The local file may still be in use; keep exactly one copy of this key.
      sed -i '/^auto_install=/d' "$CONFIG_FILE"
      echo "auto_install=$LOCAL_AUTO_INSTALL" >> "$CONFIG_FILE"
    fi

    # Publish the final settings for the unprivileged browser and idle watcher.
    # A fresh cp from the private diagnostic snapshot inherits root-only 0600;
    # remote replacement and sed -i retain that mode. Normalize only the
    # effective file after those writes, keeping the source snapshot private.
    if [ -f "$CONFIG_FILE" ]; then
      ${pkgs.coreutils}/bin/chown root:kiosk -- "$CONFIG_FILE"
      ${pkgs.coreutils}/bin/chmod 0640 -- "$CONFIG_FILE"
    fi

    # 6. Apply WiFi configuration
    if [ -f "$CONFIG_FILE" ]; then
      CONNECTION=$(grep -E "^connection=" "$CONFIG_FILE" | cut -d'=' -f2- | xargs || echo "wired")
      WIFI_SSID=$(grep -E "^wifi_ssid=" "$CONFIG_FILE" | cut -d'=' -f2- | xargs || echo "")
      WIFI_PASS=$(grep -E "^wifi_password=" "$CONFIG_FILE" | cut -d'=' -f2- | xargs || echo "")

      if [ "$CONNECTION" = "wifi" ] && [ -n "$WIFI_SSID" ]; then
        echo "[kiosk-config] Configuring WiFi"
        ${pkgs.wpa_supplicant}/bin/wpa_passphrase "$WIFI_SSID" "$WIFI_PASS" > /etc/wpa_supplicant.conf
      fi
    fi

    # 7. Apply timezone
    if [ -f "$CONFIG_FILE" ]; then
      TZ=$(grep -E "^timezone=" "$CONFIG_FILE" | cut -d'=' -f2- | xargs || echo "")
      if [ -n "$TZ" ]; then
        ln -sf "/usr/share/zoneinfo/$TZ" /etc/localtime 2>/dev/null || true
      fi
    fi

    # 8. USB policy is enforced by kiosk-usb-automount after this service.
    # Remove the obsolete runtime ignore rule on upgrades, if present.
    if [ -f /etc/udev/rules.d/99-kiosk-block-usb.rules ]; then
      rm -f /etc/udev/rules.d/99-kiosk-block-usb.rules 2>/dev/null || true
      udevadm control --reload-rules 2>/dev/null || true
    fi

    # 9. Apply Chromium whitelist
    if [ -f "$CONFIG_FILE" ]; then
      WHITELIST=$(grep -E "^whitelist=" "$CONFIG_FILE" | cut -d'=' -f2- | xargs || echo "")
      if [ -n "$WHITELIST" ]; then
        ALLOW_LIST=$(echo "$WHITELIST" | tr '|' '\n' | sed 's/.*/"&"/' | tr '\n' ',' | sed 's/,$//')
        cat > /etc/chromium/policies/managed/kiosk-whitelist.json <<POLICY
    {
      "URLBlocklist": ["*"],
      "URLAllowlist": [$ALLOW_LIST]
    }
    POLICY
        echo "[kiosk-config] Whitelist applied"
      fi
    fi

    # Commit only after the effective configuration was published and applied.
    ${pkgs.python3}/bin/python3 ${../scripts/kiosk-config-cache.py} commit \
      --cache-dir "$CACHE_DIR" --pending "$PENDING_CONFIG"
    echo "[kiosk-config] Configuration complete"
  '';
in
{
  systemd.services.kiosk-config-fetcher = {
    description = "Fetch and apply kiosk configuration";
    wantedBy = [ "multi-user.target" ];
    before = [ "cage-tty1.service" "kiosk-idle-watcher.service" ];
    after = [ "network-online.target" ];
    wants = [ "network-online.target" ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      ExecStart = "${configFetcherScript}";
      StateDirectory = "kiosk-config";
      StateDirectoryMode = "0700";
      RuntimeDirectory = "kiosk-config";
      RuntimeDirectoryMode = "0700";
    };
  };

  # Ship default config with the image
  environment.etc."kiosk/default.conf" = {
    source = ../configs/default.conf;
    mode = "0644";
  };

  systemd.tmpfiles.rules = [
    "d /etc/kiosk 0755 root root -"
    "d /etc/chromium/policies/managed 0755 root root -"
  ];
}
