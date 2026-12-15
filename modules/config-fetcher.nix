{ config, lib, pkgs, ... }:

let
  configLibrary = pkgs.writeTextDir "kiosk_config.py"
    (builtins.readFile ../scripts/kiosk_config.py);
  configLoader = pkgs.writeShellScriptBin "kiosk-config-loader" ''
    export PYTHONPATH=${configLibrary}
    export PYTHONTZPATH=${pkgs.tzdata}/share/zoneinfo
    export PATH=${lib.makeBinPath [ pkgs.curl pkgs.util-linux ]}:/run/current-system/sw/bin:$PATH
    exec ${pkgs.python3}/bin/python3 ${../scripts/kiosk-config-loader.py} "$@"
  '';
in {
  system.build.kioskConfigLoader = configLoader;
  environment.systemPackages = [ configLoader ];

  # Apply local network settings before contacting the remote configuration URL.
  # No dependency on network-online.target: an unplugged cable must not prevent
  # configuration fallback or local maintenance.
  systemd.services.kiosk-config-fetcher = {
    description = "Validate and apply kiosk configuration";
    wantedBy = [ "multi-user.target" ];
    after = [ "NetworkManager.service" "firewall.service" ];
    wants = [ "NetworkManager.service" ];
    before = [ "cage-tty1.service" "kiosk-installer-gate.service" ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      ExecStart = "${configLoader}/bin/kiosk-config-loader --boot";
      TimeoutStartSec = 240;
      UMask = "0077";
    };
  };

  environment.etc."kiosk/default.conf" = {
    source = ../configs/default.conf;
    mode = "0644";
  };
  environment.etc."kiosk/xkb-rules.xml".source =
    "${pkgs.xkeyboard_config}/share/X11/xkb/rules/evdev.xml";
  systemd.tmpfiles.rules = [
    "d /etc/kiosk 0755 root root -"
    "d /run/kiosk 0755 root root -"
    "d /var/lib/kiosk 0700 root root -"
    "d /var/lib/kiosk/config 0700 root root -"
    "d /etc/chromium/policies/managed 0755 root root -"
  ];
}
