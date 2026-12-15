{ config, lib, pkgs, ... }:

let
  systemSettings = config.system.build.kioskSystemSettings;
  adminCommand = pkgs.writeShellScriptBin "kiosk-admin" ''
    case "''${1:-help}" in
      status)
        exec ${pkgs.systemd}/bin/systemctl --no-pager status cage-tty1.service kiosk-config-fetcher.service
        ;;
      logs)
        exec ${pkgs.systemd}/bin/journalctl --no-pager -n 200 -u cage-tty1.service -u kiosk-config-fetcher.service -u kiosk-sshd.service
        ;;
      restart-session)
        exec ${pkgs.systemd}/bin/systemctl --no-ask-password restart cage-tty1.service
        ;;
      reboot)
        exec ${pkgs.systemd}/bin/systemctl --no-ask-password reboot
        ;;
      *)
        echo 'Usage: kiosk-admin {status|logs|restart-session|reboot}'
        exit 2
        ;;
    esac
  '';
in
{
  # The daemon is available in the image but has no boot target. Only a valid
  # local admin_ssh setting and public key cause the root loader to start it.
  services.openssh.enable = false;
  users.users.sshd = {
    isSystemUser = true;
    group = "sshd";
    description = "SSH privilege separation user";
  };
  users.groups.sshd = { };
  users.groups.kiosk-admin = { };
  users.users.admin = {
    isNormalUser = true;
    hashedPassword = "!";
    extraGroups = [ "kiosk-admin" "systemd-journal" ];
  };
  security.pam.services.sshd = {
    startSession = true;
    showMotd = false;
    unixAuth = false;
  };

  systemd.services.kiosk-sshd = {
    description = "Locally authorized kiosk SSH maintenance";
    after = [ "network.target" "firewall.service" ];
    requires = [ "firewall.service" ];
    unitConfig.ConditionPathExists = "/run/kiosk/ssh-enabled";
    preStart = ''
      if [ ! -s /var/lib/kiosk/ssh/ssh_host_ed25519_key ]; then
        ${pkgs.openssh}/bin/ssh-keygen -q -t ed25519 -N "" -f /var/lib/kiosk/ssh/ssh_host_ed25519_key
      fi
      ${pkgs.openssh}/bin/sshd -t -f /run/kiosk/sshd_config
    '';
    serviceConfig = {
      ExecStart = "${pkgs.openssh}/bin/sshd -D -e -f /run/kiosk/sshd_config";
      Restart = "on-failure";
      RestartSec = 3;
      TimeoutStopSec = 10;
      # Revoking local SSH permission also disconnects existing sessions.
      KillMode = "control-group";
      StateDirectory = "kiosk/ssh";
      StateDirectoryMode = "0700";
      UMask = "0077";
    };
  };

  assertions = [{
    assertion = !config.networking.nftables.enable;
    message = "Kiosk SSH's runtime port gate currently requires the NixOS iptables firewall.";
  }];
  networking.firewall = {
    # Recreate the gate on firewall reload, preserving only a locally authorized
    # SSH port. Without the root-owned authorization marker both chains are empty.
    extraCommands = ''
      ${systemSettings}/bin/kiosk-system-settings firewall
    '';
    extraStopCommands = ''
      ${pkgs.iptables}/bin/iptables -w 5 -F kiosk-ssh 2>/dev/null || true
      ${pkgs.iptables}/bin/iptables -w 5 -X kiosk-ssh 2>/dev/null || true
      ${pkgs.iptables}/bin/ip6tables -w 5 -F kiosk-ssh 2>/dev/null || true
      ${pkgs.iptables}/bin/ip6tables -w 5 -X kiosk-ssh 2>/dev/null || true
    '';
  };

  # The maintenance account can inspect logs, restart only the kiosk session,
  # and request a normal reboot. It does not get a general root shell or sudo.
  security.polkit.extraConfig = ''
    polkit.addRule(function(action, subject) {
      if (subject.user !== "admin" || !subject.isInGroup("kiosk-admin")) {
        return polkit.Result.NOT_HANDLED;
      }
      if (action.id === "org.freedesktop.systemd1.manage-units" &&
          action.lookup("unit") === "cage-tty1.service" &&
          action.lookup("verb") === "restart") {
        return polkit.Result.YES;
      }
      if (action.id === "org.freedesktop.login1.reboot" ||
          action.id === "org.freedesktop.login1.reboot-multiple-sessions") {
        return polkit.Result.YES;
      }
      return polkit.Result.NOT_HANDLED;
    });
  '';

  environment.systemPackages = [ adminCommand pkgs.openssh ];
}
