{ config, lib, pkgs, ... }:

let
  browserPolicy = pkgs.writeShellScriptBin "kiosk-browser-policy" ''
    exec ${pkgs.python3}/bin/python3 ${../scripts/kiosk-browser-policy.py} \
      --base ${../assets/kiosk-policy-base.json} "$@"
  '';
in {
  # Disable virtual consoles and Ctrl+Alt+Del
  services.logind.extraConfig = ''
    NAutoVTs=0
    ReserveVT=0
    HandleRebootKey=ignore
    HandleRebootKeySec=0
  '';

  # Boot fallback and runtime generator use one baseline. The config service
  # atomically replaces this /etc symlink after validating the effective config.
  # Chromium 138 has no MaximumTabsPerBrowser policy; window management belongs
  # to the kiosk compositor, not an ignored browser policy.
  environment.etc."chromium/policies/managed/kiosk-policy.json".source =
    ../assets/kiosk-policy-base.json;
  environment.systemPackages = [ browserPolicy ];

  # Disable core dumps
  systemd.coredump.enable = false;

  # No sudo for kiosk user
  security.sudo.enable = false;
}
