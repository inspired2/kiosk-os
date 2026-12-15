{ config, lib, pkgs, ... }:

let
  systemSettings = pkgs.writeShellScriptBin "kiosk-system-settings" ''
    export PATH=${lib.makeBinPath [ pkgs.networkmanager pkgs.systemd pkgs.openssh pkgs.iptables pkgs.coreutils ]}:$PATH
    exec ${pkgs.python3}/bin/python3 ${../scripts/kiosk-system-settings.py} "$@"
  '';
in
{
  # The root configuration service prepares the selected connection before it
  # fetches a remote configuration. No network applet is exposed to customers.
  networking = {
    hostName = "kiosk";
    useDHCP = false;
    dhcpcd.enable = false;
    wireless.enable = false;
    networkmanager = {
      enable = true;
      settings.main = {
        no-auto-default = "*";
        # DHCP must not replace the administrator's configured kiosk name.
        hostname-mode = "none";
      };
    };
    firewall = {
      enable = true;
      allowedTCPPorts = [ ];
      allowedUDPPorts = [ ];
    };
  };

  # Never wait for connectivity before the service that configures Wi-Fi.
  systemd.services.NetworkManager-wait-online.enable = false;
  systemd.services.kiosk-config-fetcher = {
    after = [ "NetworkManager.service" "firewall.service" ];
    wants = [ "NetworkManager.service" ];
  };

  security.polkit.extraConfig = ''
    polkit.addRule(function(action, subject) {
      if (subject.user === "kiosk" &&
          (action.id.indexOf("org.freedesktop.NetworkManager.") === 0 ||
           action.id.indexOf("org.freedesktop.ModemManager1.") === 0)) {
        return polkit.Result.NO;
      }
    });
  '';

  system.build.kioskSystemSettings = systemSettings;
  environment.systemPackages = [ systemSettings ];

  services.timesyncd.enable = true;
  time.timeZone = lib.mkDefault "Europe/Berlin";
  services.avahi = {
    enable = true;
    nssmdns4 = true;
  };
}
