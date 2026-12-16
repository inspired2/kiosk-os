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

  session = writeShellScriptBin "kiosk-picker-session" ''
    set -euo pipefail
    : "''${XDG_CONFIG_HOME:?private session configuration is required}"
    ${pkgs.coreutils}/bin/mkdir -m 0700 -p "$XDG_CONFIG_HOME/xdg-desktop-portal"
    ${pkgs.coreutils}/bin/cp ${portalConfig} "$XDG_CONFIG_HOME/xdg-desktop-portal/portals.conf"
    export XDG_CURRENT_DESKTOP=kiosk
    unset XDG_DESKTOP_PORTAL_DIR
    export NIX_XDG_DESKTOP_PORTAL_DIR=${backend}/share/xdg-desktop-portal/portals
    export GDK_BACKEND=wayland
    export GSETTINGS_BACKEND=memory
    # Helpers inherit the effective UTF-8 locale and the live Cage display.
    # The bus is disposable too; it ends when the supervisor exits.
    exec ${dbus}/bin/dbus-run-session --config-file=${busConfig} -- \
      ${python3}/bin/python3 ${../scripts/kiosk-picker-session.py} \
      --backend ${backend}/bin/kiosk-usb-picker-portal \
      --frontend ${xdg-desktop-portal}/libexec/xdg-desktop-portal \
      --gdbus ${glib.bin}/bin/gdbus -- \
      ${browser}/bin/kiosk-guarded-chromium "$@"
  '';
in
assert lib.assertMsg (chromium.version == "159.0.8154.58")
  "Review the USB-only chooser fallback guard before changing Chromium.";
assert lib.assertMsg (cage.version == "0.3.1")
  "Review native GTK chooser cancellation and transient-parent lifetime before changing Cage.";
{
  inherit backend browser browserPackage session guard busConfig portalConfig imagePreview;
}
