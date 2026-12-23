{ config, lib, pkgs, ... }:

let
  usbPicker = pkgs.callPackage ../lib/kiosk-usb-picker.nix {};
  kioskStartScript = pkgs.writeShellScript "kiosk-start" ''
    set -euo pipefail
    echo "[kiosk] Launcher started"

    CONFIG_FILE="/etc/kiosk/config"
    HOMEPAGE="https://example.com"
    WALLPAPER=""
    WALLPAPER_PID=""
    SESSION_DIR=""
    BROWSER_MODE="kiosk"
    KIOSK_LOCALE="en_US.UTF-8"

    cleanup_session() {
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
      if [ -n "$SESSION_DIR" ]; then
        if ! ${pkgs.coreutils}/bin/rm -rf -- "$SESSION_DIR"; then
          echo "[kiosk] Session cleanup deferred to systemd" >&2
        fi
      fi
      echo "[kiosk] Launcher exited with status $kiosk_exit_status" >&2
      exit "$kiosk_exit_status"
    }
    trap cleanup_session EXIT

    # systemd creates this private directory under /run for each Cage session.
    # Never fall back to Chromium's persistent profile in /home/kiosk.
    if [ -z "''${RUNTIME_DIRECTORY:-}" ]; then
      echo "[kiosk] Session runtime directory is unavailable" >&2
      exit 1
    fi
    umask 077
    SESSION_DIR=$(${pkgs.coreutils}/bin/mktemp -d -- "$RUNTIME_DIRECTORY/session.XXXXXXXX")
    export XDG_CONFIG_HOME="$SESSION_DIR/config"
    export XDG_CACHE_HOME="$SESSION_DIR/cache"
    export XDG_DATA_HOME="$SESSION_DIR/data"
    ${pkgs.coreutils}/bin/mkdir -m 0700 -- \
      "$SESSION_DIR/profile" "$XDG_CONFIG_HOME" "$XDG_CACHE_HOME" "$XDG_DATA_HOME"
    # Keep HOME and XDG_RUNTIME_DIR unchanged: USB links and Wayland use them.

    # Parse config
    if [ -f "$CONFIG_FILE" ]; then
      while IFS='=' read -r key value; do
        [[ "$key" =~ ^#.*$ || -z "$key" ]] && continue
        key=$(echo "$key" | xargs)
        # Public-key comments may contain quotes; only the SSH helper parses
        # these repeated entries. They must not interrupt browser startup.
        [ "$key" = "admin_ssh_key" ] && continue
        if [ "$key" = "locale" ]; then
          # A malformed locale must not prevent the browser from starting.
          KIOSK_LOCALE=$(printf '%s\n' "''${value%$'\r'}" | xargs 2>/dev/null) || KIOSK_LOCALE=""
          continue
        fi
        value=$(echo "$value" | xargs)
        case "$key" in
          homepage) HOMEPAGE="$value" ;;
          wallpaper) WALLPAPER="$value" ;;
          browser_mode) BROWSER_MODE="$value" ;;
        esac
      done < "$CONFIG_FILE"
    fi
    echo "[kiosk] Configuration parsed"

    # Chromium on Linux and the native file chooser use the process locale.
    case "$KIOSK_LOCALE" in
      en_US.UTF-8|ru_RU.UTF-8) ;;
      *)
        echo "[kiosk] Unsupported locale; using en_US.UTF-8" >&2
        KIOSK_LOCALE="en_US.UTF-8"
        ;;
    esac
    export LANG="$KIOSK_LOCALE"
    export LC_ALL="$KIOSK_LOCALE"
    export LC_MESSAGES="$KIOSK_LOCALE"
    export LANGUAGE="''${KIOSK_LOCALE%%_*}"

    # Installer override
    if [ -f /tmp/kiosk-homepage-override ]; then
      HOMEPAGE=$(cat /tmp/kiosk-homepage-override)
    fi

    # Wallpaper
    if [ -n "$WALLPAPER" ]; then
      echo "[kiosk] Downloading wallpaper"
      if ${pkgs.curl}/bin/curl -sfL "$WALLPAPER" -o "$SESSION_DIR/wallpaper.jpg" \
        --connect-timeout 10 --max-time 30 2>/dev/null; then
        if [ -f "$SESSION_DIR/wallpaper.jpg" ]; then
          ${pkgs.swaybg}/bin/swaybg -i "$SESSION_DIR/wallpaper.jpg" -m fill &
          WALLPAPER_PID=$!
        fi
      else
        ${pkgs.coreutils}/bin/rm -f -- "$SESSION_DIR/wallpaper.jpg"
        echo "[kiosk] Wallpaper download failed; continuing without wallpaper" >&2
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

    # Keep the shell so the EXIT trap removes the profile and reaps wallpaper.
    # The portal and browser share a private, supervised session bus.
    echo "[kiosk] Starting USB picker and browser"
    ${usbPicker.session}/bin/kiosk-picker-session \
      $MODE_FLAGS \
      --user-data-dir="$SESSION_DIR/profile" \
      --disk-cache-dir="$XDG_CACHE_HOME/chromium" \
      --homepage="$HOMEPAGE" \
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
    # Cage initializes the keyboard before it starts the browser launcher.
    environment = {
      XKB_DEFAULT_LAYOUT = "ru,us";
      XKB_DEFAULT_OPTIONS = "grp:win_space_toggle";
    };
    serviceConfig = {
      # PAM moves this login session into a session scope. Keep an identifier
      # on its inherited journal streams so boot reports can find Cage and
      # launcher errors even when journalctl -u cage-tty1 cannot.
      SyslogIdentifier = "kiosk-session";
      Restart = "always";
      RestartSec = 2;
      KillMode = "control-group";
      RuntimeDirectory = "kiosk-session";
      RuntimeDirectoryMode = "0700";
      RuntimeDirectoryPreserve = "no";
      UMask = "0077";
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

  i18n.supportedLocales = [
    "C.UTF-8/UTF-8"
    "en_US.UTF-8/UTF-8"
    "ru_RU.UTF-8/UTF-8"
  ];

  hardware.graphics.enable = true;
}
