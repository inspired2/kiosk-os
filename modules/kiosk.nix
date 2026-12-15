{ config, lib, pkgs, ... }:

let
  kioskStartScript = pkgs.writeShellScript "kiosk-start" ''
    set -euo pipefail

    CONFIG_FILE="/etc/kiosk/config"
    HOMEPAGE="https://example.com"
    WALLPAPER=""
    WALLPAPER_PID=""
    BROWSER_MODE="kiosk"

    cleanup_wallpaper() {
      local kiosk_exit_status=$?
      local kiosk_child_pid
      trap - EXIT
      if [ -n "$WALLPAPER_PID" ]; then
        # Only stop our still-running/stopped wallpaper job, not a recycled PID.
        # This disposable helper must not keep Cage's client pipe open.
        for kiosk_child_pid in $(jobs -pr) $(jobs -ps); do
          if [ "$kiosk_child_pid" = "$WALLPAPER_PID" ]; then
            kill -KILL "$WALLPAPER_PID" 2>/dev/null || true
          fi
        done
        wait "$WALLPAPER_PID" 2>/dev/null || true
      fi
      exit "$kiosk_exit_status"
    }
    trap cleanup_wallpaper EXIT

    # Parse config
    if [ -f "$CONFIG_FILE" ]; then
      while IFS='=' read -r key value; do
        [[ "$key" =~ ^#.*$ || -z "$key" ]] && continue
        key=$(echo "$key" | xargs)
        value=$(echo "$value" | xargs)
        case "$key" in
          homepage) HOMEPAGE="$value" ;;
          wallpaper) WALLPAPER="$value" ;;
          browser_mode) BROWSER_MODE="$value" ;;
        esac
      done < "$CONFIG_FILE"
    fi

    # Installer override
    if [ -f /tmp/kiosk-homepage-override ]; then
      HOMEPAGE=$(cat /tmp/kiosk-homepage-override)
    fi

    # Wallpaper
    if [ -n "$WALLPAPER" ]; then
      ${pkgs.curl}/bin/curl -sL "$WALLPAPER" -o /tmp/wallpaper.jpg 2>/dev/null || true
      if [ -f /tmp/wallpaper.jpg ]; then
        ${pkgs.swaybg}/bin/swaybg -i /tmp/wallpaper.jpg -m fill &
        WALLPAPER_PID=$!
      fi
    elif [ -f /etc/kiosk/wallpaper-default.jpg ]; then
      ${pkgs.swaybg}/bin/swaybg -i /etc/kiosk/wallpaper-default.jpg -m fill &
      WALLPAPER_PID=$!
    fi

    # Browser mode flags
    MODE_FLAGS=""
    case "$BROWSER_MODE" in
      fullscreen) MODE_FLAGS="--start-fullscreen" ;;
      *)          MODE_FLAGS="--kiosk" ;;
    esac

    # Keep the shell until Chromium exits so the EXIT trap reaps wallpaper.
    ${pkgs.chromium}/bin/chromium \
      $MODE_FLAGS \
      --no-first-run \
      --noerrdialogs \
      --disable-infobars \
      --disable-session-crashed-bubble \
      --disable-component-update \
      --disable-background-networking \
      --disable-client-side-phishing-detection \
      --disable-extensions \
      --disable-translate \
      --disable-sync \
      --disable-features=TranslateUI \
      --disable-gpu \
      --incognito \
      --ozone-platform=wayland \
      "$HOMEPAGE"
  '';
in
{
  users.users.kiosk = {
    isNormalUser = true;
    home = "/home/kiosk";
    group = "kiosk";
  };
  users.groups.kiosk = {};

  services.cage = {
    enable = true;
    user = "kiosk";
    program = "${kioskStartScript}";
    extraArguments = [ "-d" ];
  };

  # Closing the last browser window normally ends Chromium and Cage cleanly.
  # Restart on successful exits too, so the kiosk returns to its homepage.
  systemd.services.cage-tty1 = {
    unitConfig.StartLimitIntervalSec = 0;
    serviceConfig = {
      Restart = "always";
      RestartSec = 2;
      KillMode = "control-group";
    };
  };

  systemd.tmpfiles.rules = [
    "d /etc/kiosk 0755 root root -"
  ];

  environment.systemPackages = with pkgs; [
    chromium
    cage
    swaybg
    curl
  ];

  environment.sessionVariables = {
    NIXOS_OZONE_WL = "1";
  };

  hardware.graphics.enable = true;
}
