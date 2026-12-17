{ pkgs, ... }:

let
  diagnosticCommand = action: pkgs.writeShellScript "kiosk-boot-diagnostics-${action}" ''
    exec ${pkgs.python3}/bin/python3 ${../scripts/kiosk-boot-diagnostics.py} ${action} \
      --state-dir /run/kiosk-boot-diagnostics \
      --device /dev/disk/by-label/KIOSK_CFG \
      --mount ${pkgs.util-linux.mount}/bin/mount \
      --umount ${pkgs.util-linux.mount}/bin/umount \
      --udevadm ${pkgs.systemd}/bin/udevadm \
      --systemctl ${pkgs.systemd}/bin/systemctl \
      --journalctl ${pkgs.systemd}/bin/journalctl \
      --lspci ${pkgs.pciutils}/bin/lspci \
      --ps ${pkgs.procps}/bin/ps
  '';
in
{
  # Read the local opt-in before normal configuration/network startup. A
  # simple service completes ExecStartPre before releasing its Before= jobs;
  # the later snapshots run concurrently with the normal boot.
  systemd.services.kiosk-boot-diagnostics = {
    description = "Capture optional kiosk boot diagnostics on KIOSK_CFG";
    wantedBy = [ "multi-user.target" ];
    after = [
      "local-fs.target"
      "systemd-journald.service"
      "systemd-udev-trigger.service"
    ];
    before = [ "kiosk-config-fetcher.service" ];
    serviceConfig = {
      Type = "simple";
      ExecStartPre = [ "${diagnosticCommand "prepare"}" ];
      ExecStart = "${diagnosticCommand "collect"}";
      ExecStopPost = [ "${diagnosticCommand "cleanup"}" ];
      RuntimeDirectory = "kiosk-boot-diagnostics";
      RuntimeDirectoryMode = "0700";
      # The config fetcher may still be waiting for network-online after the
      # capture ends. Keep its private local-config snapshot until reboot.
      RuntimeDirectoryPreserve = "yes";
      UMask = "0077";
      TimeoutStartSec = 30;
      TimeoutStopSec = 10;
      RuntimeMaxSec = 180;
      KillMode = "control-group";
    };
  };
}
