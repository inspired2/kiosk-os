{ config, lib, pkgs, ... }:

let
  runtimeModule = pkgs.writeTextDir "kiosk_session.py"
    (builtins.readFile ../scripts/kiosk_session.py);
  powerHelper = pkgs.writeShellScript "kiosk-power-schedule" ''
    export PYTHONPATH=${runtimeModule}
    export PYTHONTZPATH=${pkgs.tzdata}/share/zoneinfo
    export PYTHONDONTWRITEBYTECODE=1
    export PYTHONNOUSERSITE=1
    exec ${pkgs.python3}/bin/python3 ${../scripts/kiosk-reboot-schedule.py} \
      "$@" --systemctl ${config.systemd.package}/bin/systemctl
  '';
in
{
  # Idle/DPMS watchers now start inside the real compositor environment through
  # the trusted native session supervisor, not a guessed WAYLAND_DISPLAY.
  systemd.services.kiosk-power-schedule = {
    description = "Apply validated kiosk maintenance schedule";
    wantedBy = [ "multi-user.target" ];
    requires = [ "kiosk-config-fetcher.service" ];
    after = [ "kiosk-config-fetcher.service" "kiosk-installer-gate.service" ];
    before = [ "cage-tty1.service" ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      ExecStart = "${powerHelper} apply";
      UMask = "0077";
    };
  };

  # The root helper creates a runtime timer only when reboot_at is configured.
  # Persistent=false means an old missed time is not replayed after boot.
  systemd.services.kiosk-scheduled-reboot = {
    description = "Scheduled kiosk maintenance reboot";
    after = [ "kiosk-installer-gate.service" ];
    unitConfig.ConditionPathExists = "!/tmp/kiosk-homepage-override";
    serviceConfig = {
      Type = "oneshot";
      ExecStart = "${powerHelper} reboot";
    };
  };
}
