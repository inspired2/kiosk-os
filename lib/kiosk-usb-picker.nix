{ lib, pkgs, stdenvNoCC, python3, gtk3, wrapGAppsHook3, gobject-introspection, makeWrapper,
  dbus, glib, xdg-desktop-portal, chromium, cage, writeText, writeShellScriptBin }:

let
  # Chromium 159 tries the portal first, but still falls back to native GTK
  # when FileChooser version 3 is unavailable. Keep its reviewed GTK3 loader
  # and Wayland dialog lifetime tied to the native cancellation guard below.
  guard = pkgs.callPackage ./kiosk-gtk-guard.nix {};
  browserPackage = chromium.override { gtk3 = guard.gtk; };
  python = python3.withPackages (packages: [ packages.pygobject3 ]);
  imagePreview = pkgs.callPackage ./kiosk-image-preview.nix {};

  backend = stdenvNoCC.mkDerivation {
    pname = "kiosk-usb-picker-portal";
    version = "1";
    src = ../scripts;
    nativeBuildInputs = [ makeWrapper wrapGAppsHook3 gobject-introspection ];
    buildInputs = [ gtk3 ];
    dontBuild = true;
    installPhase = ''
      runHook preInstall
      mkdir -p "$out/bin" "$out/libexec" "$out/share/xdg-desktop-portal/portals"
      cp kiosk-usb-picker-portal.py kiosk_usb_picker.py kiosk_usb_previews.py "$out/libexec/"
      makeWrapper ${python}/bin/python3 "$out/bin/kiosk-usb-picker-portal" \
        --add-flags "$out/libexec/kiosk-usb-picker-portal.py" \
        --set KIOSK_IMAGE_PREVIEW ${imagePreview.package}/bin/kiosk-image-preview
      cat > "$out/share/xdg-desktop-portal/portals/kiosk.portal" <<'EOF'
      [portal]
      DBusName=org.freedesktop.impl.portal.desktop.kiosk
      Interfaces=org.freedesktop.impl.portal.FileChooser;
      UseIn=kiosk;
      EOF
      # The current frontend uses XDG_DESKTOP_PORTAL_DIR for both backend
      # definitions and policy, ignoring the ordinary XDG config directories.
      cp ${portalConfig} "$out/share/xdg-desktop-portal/portals/portals.conf"
      runHook postInstall
    '';
    meta.platforms = lib.platforms.linux;
  };

  # No standard_session_servicedirs: only the supervised processes may run on
  # this bus. A generic GTK portal backend cannot be auto-activated as fallback.
  busConfig = writeText "kiosk-picker-bus.conf" ''
    <!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN"
      "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
    <busconfig>
      <type>session</type>
      <listen>unix:tmpdir=/tmp</listen>
      <auth>EXTERNAL</auth>
      <policy context="default">
        <allow send_destination="*"/>
        <allow receive_sender="*"/>
        <allow own="*"/>
      </policy>
    </busconfig>
  '';

  portalConfig = writeText "kiosk-portals.conf" ''
    [preferred]
    default=none
    org.freedesktop.impl.portal.FileChooser=kiosk
  '';

  browser = writeShellScriptBin "kiosk-guarded-chromium" ''
    set -euo pipefail
    # This loader requires the reviewed GTK3 library before Chromium's GTK
    # selection runs. If that cannot be guaranteed, startup fails closed.
    export LD_LIBRARY_PATH="${lib.makeLibraryPath [ guard.gtk ]}''${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
    export LD_PRELOAD="${guard.loader}/lib/libkiosk-gtk-guard.so"
    # ld.so may ignore a missing LD_PRELOAD file. This check also links the
    # loader as a mandatory dependency and must succeed before browser exec.
    ${guard.loader}/bin/kiosk-gtk-guard-check || exit 126
    exec ${browserPackage}/bin/chromium --gtk-version=3 "$@"
  '';

  # Keep the production and startup-test launchers on exactly the same portal
  # discovery, policy and private-bus path. The final child is chosen at build
  # time, never from kiosk configuration or a runtime environment override.
  mkSession = browserCommand: writeShellScriptBin "kiosk-picker-session" ''
    set -euo pipefail
    : "''${XDG_CONFIG_HOME:?private session configuration is required}"
    export XDG_CURRENT_DESKTOP=kiosk
    unset NIX_XDG_DESKTOP_PORTAL_DIR
    export XDG_DESKTOP_PORTAL_DIR=${backend}/share/xdg-desktop-portal/portals
    export GDK_BACKEND=wayland
    export GSETTINGS_BACKEND=memory
    # Helpers inherit the effective UTF-8 locale and the live Cage display.
    # The bus is disposable too; it ends when the supervisor exits.
    # dbus-run-session otherwise searches PATH for the daemon, even when the
    # runner itself was launched by its absolute store path.
    exec ${dbus}/bin/dbus-run-session \
      --dbus-daemon=${dbus}/bin/dbus-daemon --config-file=${busConfig} -- \
      ${python3}/bin/python3 ${../scripts/kiosk-picker-session.py} \
      --backend ${backend}/bin/kiosk-usb-picker-portal \
      --frontend ${xdg-desktop-portal}/libexec/xdg-desktop-portal \
      --gdbus ${glib.bin}/bin/gdbus -- \
      ${lib.escapeShellArgs browserCommand} "$@"
  '';

  session = mkSession [ "${browser}/bin/kiosk-guarded-chromium" ];

  startupProbe = pkgs.writeShellScript "kiosk-picker-startup-probe" ''
    set -euo pipefail
    : "''${KIOSK_STARTUP_MARKER:?startup marker path is required}"
    # Only the supervisor's final child can produce the success marker. Query
    # the real frontend again after both supervised helpers became ready.
    kiosk_portal_version=$(${glib.bin}/bin/gdbus call --session \
      --dest org.freedesktop.portal.Desktop \
      --object-path /org/freedesktop/portal/desktop \
      --method org.freedesktop.DBus.Properties.Get \
      org.freedesktop.portal.FileChooser version)
    if ! printf '%s\n' "$kiosk_portal_version" | \
      ${pkgs.gnugrep}/bin/grep -Eq '^\(<uint32 ([3-9]|[1-9][0-9]+)>,\)$'; then
      printf 'Unexpected FileChooser version: %s\n' "$kiosk_portal_version" >&2
      exit 1
    fi
    printf '%s\n' "$kiosk_portal_version" > "$KIOSK_STARTUP_MARKER"
  '';

  startupSession = mkSession [ startupProbe ];

  startupTests = pkgs.runCommand "kiosk-usb-picker-startup-tests" {} ''
    set -euo pipefail
    mkdir -p "$out"
    # Keep writable state separate from Nix's build HOME. Cage creates a real
    # Wayland display; the backend, frontend, bus and readiness probes are the
    # production programs, with service activation still disabled.
    export XDG_RUNTIME_DIR="$TMPDIR/kiosk-picker-runtime"
    export XDG_CONFIG_HOME="$TMPDIR/kiosk-picker-config"
    export XDG_CACHE_HOME="$TMPDIR/kiosk-picker-cache"
    export XDG_DATA_HOME="$TMPDIR/kiosk-picker-data"
    install -d -m0700 "$XDG_RUNTIME_DIR" "$XDG_CONFIG_HOME" \
      "$XDG_CACHE_HOME" "$XDG_DATA_HOME"
    unset DISPLAY WAYLAND_DISPLAY DBUS_SESSION_BUS_ADDRESS DBUS_SESSION_BUS_PID
    export WLR_BACKENDS=headless
    export WLR_HEADLESS_OUTPUTS=1
    export WLR_RENDERER=pixman
    export LANG=C.UTF-8
    export LC_ALL=C.UTF-8
    export PYTHONDONTWRITEBYTECODE=1
    export G_MESSAGES_DEBUG=all
    export KIOSK_STARTUP_MARKER="$out/frontend-ready"

    # This check must fail if a socket, compositor or helper cannot start.
    # Bound the entire launch and cleanup, including a stalled helper.
    if ${pkgs.coreutils}/bin/timeout --signal=TERM --kill-after=10s 45s \
      ${cage}/bin/cage -d -- ${startupSession}/bin/kiosk-picker-session \
      > "$out/startup.log" 2>&1; then
      if [ ! -s "$KIOSK_STARTUP_MARKER" ]; then
        cat "$out/startup.log" >&2
        printf 'Picker session ended before the ready probe ran.\n' >&2
        exit 1
      fi
    else
      kiosk_startup_status=$?
      cat "$out/startup.log" >&2
      printf 'Picker startup check failed with status %s.\n' "$kiosk_startup_status" >&2
      exit "$kiosk_startup_status"
    fi
    printf 'Real Wayland backend and FileChooser frontend startup passed: '
    cat "$KIOSK_STARTUP_MARKER"
  '';
in
assert lib.assertMsg (chromium.version == "159.0.8154.58")
  "Review the USB-only chooser fallback guard before changing Chromium.";
assert lib.assertMsg (cage.version == "0.3.1")
  "Review native GTK chooser cancellation and transient-parent lifetime before changing Cage.";
{
  inherit backend browser browserPackage session guard busConfig portalConfig imagePreview startupTests;
}
