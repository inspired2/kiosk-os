{ config, lib, pkgs, ... }:

{
  # Kernel drivers for the supported customer media; NTFS uses ntfs3.
  boot.kernelModules = [ "usb_storage" "uas" "vfat" "exfat" "ntfs3" ];

  systemd.tmpfiles.rules = [
    "d /run/media/kiosk 0755 root root -"
    "L /home/kiosk/USB - - - - /run/media/kiosk"
  ];

  systemd.services.kiosk-usb-automount = {
    description = "Read-only USB automount for Chromium uploads";
    wantedBy = [ "multi-user.target" ];
    requires = [ "kiosk-config-fetcher.service" ];
    after = [ "kiosk-config-fetcher.service" "kiosk-installer-gate.service" ];
    before = [ "cage-tty1.service" ];
    path = [ pkgs.util-linux ];
    serviceConfig = {
      Type = "simple";
      ExecStart = "${pkgs.python3}/bin/python3 ${../scripts/kiosk-usb-automount.py}";
      Restart = "on-failure";
      RestartSec = 3;
      TimeoutStopSec = 30;
      # Mounts must be visible to Chromium in the host mount namespace.
      # Do not enable PrivateMounts/PrivateDevices or filesystem isolation here.
      UMask = "0022";
    };
  };
}
