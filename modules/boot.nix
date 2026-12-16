{ config, lib, pkgs, ... }:

{
  # Silent boot — no boot menu, no kernel messages, just splash
  boot = {
    loader.timeout = lib.mkForce 0;

    consoleLogLevel = 0;
    # NixOS 26.11 uses systemd in stage 1; quiet boot is controlled by the
    # kernel/systemd parameters below instead of the removed initrd.verbose.
    kernelParams = [
      "quiet"
      "splash"
      "loglevel=0"
      "rd.systemd.show_status=false"
      "rd.udev.log_level=3"
      "udev.log_priority=3"
      "vt.global_cursor_default=0"
    ];

    plymouth = {
      enable = true;
    };
  };
}
