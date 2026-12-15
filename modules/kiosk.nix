{ config, lib, pkgs, ... }:

let
  sessionRuntime = ../scripts/kiosk_session.py;
  kioskStartScript = pkgs.writeShellScript "kiosk-start" ''
    set -euo pipefail

    CONFIG_FILE="/run/kiosk/effective.json"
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
      exit "$kiosk_exit_status"
    }
    trap cleanup_session EXIT

    # The supervisor allocates a private /run directory for each browser launch.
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

    # Read typed, validated data without shell evaluation or xargs quoting.
    mapfile -d "" -t KIOSK_VALUES < <(
      ${pkgs.python3}/bin/python3 ${sessionRuntime} browser-values "$CONFIG_FILE"
    )
    if [ "''${#KIOSK_VALUES[@]}" -ne 5 ]; then
      echo "[kiosk] Validated browser configuration is unavailable" >&2
      exit 1
    fi
    HOMEPAGE="''${KIOSK_VALUES[0]}"
    BROWSER_MODE="''${KIOSK_VALUES[1]}"
    KIOSK_LOCALE="''${KIOSK_VALUES[2]}"
    WALLPAPER="''${KIOSK_VALUES[3]}"
    MUTE_FLAGS=()
    if [ "''${KIOSK_VALUES[4]}" = "no" ]; then
      MUTE_FLAGS+=(--mute-audio)
    fi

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

    # Keep the shell so the EXIT trap removes the profile and reaps wallpaper.
    ${pkgs.chromium}/bin/chromium \
      $MODE_FLAGS \
      "''${MUTE_FLAGS[@]}" \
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

  sessionPython = pkgs.python3.withPackages (ps: [ ps.pygobject3 ]);
  sessionTools = pkgs.stdenvNoCC.mkDerivation {
    pname = "kiosk-session-controls";
    version = "1";
    dontUnpack = true;
    nativeBuildInputs = [ pkgs.wrapGAppsHook3 pkgs.gobject-introspection ];
    buildInputs = [ pkgs.gtk3 pkgs.gtk-layer-shell sessionPython ];
    installPhase = ''
      mkdir -p $out/bin $out/libexec
      cp ${sessionRuntime} $out/libexec/kiosk_session.py
      cp ${../scripts/kiosk-session-ui.py} $out/libexec/kiosk-session-ui.py
      cat > $out/bin/kiosk-session-ui <<EOF
      #!${pkgs.runtimeShell}
      export PYTHONTZPATH=${pkgs.tzdata}/share/zoneinfo
      export PYTHONDONTWRITEBYTECODE=1
      ${sessionPython}/bin/python3 $out/libexec/kiosk-session-ui.py \\
        --browser ${kioskStartScript} \\
        --swaymsg ${pkgs.sway-unwrapped}/bin/swaymsg \\
        --swayidle ${pkgs.swayidle}/bin/swayidle \\
        --kill ${pkgs.coreutils}/bin/kill "\$@"
      status=\$?
      ${pkgs.sway-unwrapped}/bin/swaymsg exit >/dev/null 2>&1 || true
      exit "\$status"
      EOF
      chmod +x $out/bin/kiosk-session-ui
    '';
  };

  compositorStart = pkgs.writeShellScript "kiosk-compositor-start" ''
    set -euo pipefail
    : "''${RUNTIME_DIRECTORY:?Private kiosk runtime is required}"
    umask 077
    # Keep the Wayland runtime and HOME intact. GTK/Sway state is private too.
    export XDG_CONFIG_HOME="$RUNTIME_DIRECTORY/controls/config"
    export XDG_CACHE_HOME="$RUNTIME_DIRECTORY/controls/cache"
    export XDG_DATA_HOME="$RUNTIME_DIRECTORY/controls/data"
    ${pkgs.coreutils}/bin/mkdir -p "$XDG_CONFIG_HOME" "$XDG_CACHE_HOME" "$XDG_DATA_HOME"
    export PYTHONTZPATH=${pkgs.tzdata}/share/zoneinfo
    export PYTHONDONTWRITEBYTECODE=1
    ${pkgs.python3}/bin/python3 ${sessionRuntime} sway-config \
      --config /run/kiosk/effective.json --output "$RUNTIME_DIRECTORY/sway.conf" \
      --supervisor ${sessionTools}/bin/kiosk-session-ui --runtime "$RUNTIME_DIRECTORY"
    exec ${pkgs.sway-unwrapped}/bin/sway --config "$RUNTIME_DIRECTORY/sway.conf"
  '';
in
{
  users.users.kiosk = {
    isNormalUser = true;
    home = "/home/kiosk";
    group = "kiosk";
  };
  users.groups.kiosk = {};

  # Retain this service name for existing installer and maintenance commands.
  # Only the compositor changes: a generated Sway config provides native kiosk
  # controls, idle handling and cursor/power commands, with no desktop bindings.
  systemd.services.cage-tty1 = {
    description = "Browser kiosk with native session controls";
    enable = true;
    after = [
      "systemd-user-sessions.service" "systemd-logind.service" "getty@tty1.service"
      "plymouth-start.service" "plymouth-quit.service" "kiosk-config-fetcher.service"
      "kiosk-installer-gate.service" "kiosk-power-schedule.service"
    ];
    requires = [ "kiosk-config-fetcher.service" ];
    wants = [ "dbus.socket" "systemd-logind.service" "plymouth-quit.service" ];
    before = [ "graphical.target" ];
    wantedBy = [ "graphical.target" ];
    conflicts = [ "getty@tty1.service" ];
    restartIfChanged = false;
    unitConfig.StartLimitIntervalSec = 0;
    unitConfig.ConditionPathExists = "/dev/tty1";
    serviceConfig = {
      ExecStart = "${compositorStart}";
      User = "kiosk";
      PAMName = "cage";
      StandardInput = "tty-fail";
      StandardOutput = "journal";
      StandardError = "journal";
      TTYPath = "/dev/tty1";
      TTYReset = true;
      TTYVHangup = true;
      TTYVTDisallocate = true;
      UtmpIdentifier = "%n";
      UtmpMode = "user";
      IgnoreSIGPIPE = false;
      Restart = "always";
      RestartSec = 2;
      KillMode = "control-group";
      TimeoutStopSec = 15;
      RuntimeDirectory = "kiosk-session";
      RuntimeDirectoryMode = "0700";
      RuntimeDirectoryPreserve = "no";
      UMask = "0077";
    };
  };

  security.polkit.enable = true;
  security.pam.services.cage.text = ''
    auth    required pam_unix.so nullok
    account required pam_unix.so
    session required pam_unix.so
    session required pam_env.so conffile=/etc/pam/environment readenv=0
    session required ${config.systemd.package}/lib/security/pam_systemd.so
  '';
  systemd.defaultUnit = "graphical.target";

  systemd.tmpfiles.rules = [
    "d /etc/kiosk 0755 root root -"
  ];

  environment.systemPackages = with pkgs; [
    chromium
    swaybg
    curl
    sessionTools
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
