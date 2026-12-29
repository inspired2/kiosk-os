{ config, lib, pkgs, ... }:

let
  prepareSSH = pkgs.writeShellScript "kiosk-admin-ssh-condition" ''
    exec ${pkgs.python3}/bin/python3 ${../scripts/kiosk-admin-ssh.py} \
      --config /etc/kiosk/config \
      --state-dir /run/kiosk-admin-ssh \
      --ssh-keygen ${config.services.openssh.package}/bin/ssh-keygen
  '';
in
{
  # Include the daemon in both images. Runtime opt-in is evaluated after the
  # effective local/remote kiosk.conf has been loaded, on every daemon start.
  services.openssh = {
    enable = true;
    startWhenNeeded = false;
    ports = [ 22 ];
    openFirewall = true;
    authorizedKeysInHomedir = false;
    authorizedKeysFiles = lib.mkForce [ "/run/kiosk-admin-ssh/authorized_keys" ];
    settings = {
      AllowUsers = [ "admin" ];
      AuthenticationMethods = "publickey";
      PubkeyAuthentication = true;
      PasswordAuthentication = false;
      KbdInteractiveAuthentication = false;
      PermitRootLogin = "no";
      UsePAM = true;
    };
  };

  systemd.services.sshd = {
    requires = [ "kiosk-config-fetcher.service" ];
    after = [ "kiosk-config-fetcher.service" ];
    serviceConfig = {
      # Exit 1 skips sshd without its Restart=always policy starting a loop.
      # NixOS 26.11 generates host keys in a separate, preceding service.
      # This condition still gates runtime authorization and the listener.
      ExecCondition = "${prepareSSH}";
      RuntimeDirectory = "kiosk-admin-ssh";
      RuntimeDirectoryMode = "0755";
      RuntimeDirectoryPreserve = "no";
      UMask = "0077";
    };
  };

  # Password login stays disabled. UsePAM retains the normal NixOS account and
  # session checks while allowing a public-key login to a password-locked user.
  users.users.admin = {
    isNormalUser = true;
    extraGroups = [ "wheel" ];
    openssh.authorizedKeys.keys = [ ];
  };

  # SSH keys authorize the administrator account. Allow that account to open
  # a root maintenance shell without creating a shared account/root password.
  # The kiosk user cannot execute the privileged wrappers, and wheel membership
  # alone does not grant passwordless elevation to any other account.
  security.sudo = {
    enable = true;
    execWheelOnly = true;
    wheelNeedsPassword = true;
    extraRules = [
      {
        users = [ "admin" ];
        runAs = "root";
        commands = [
          {
            command = "ALL";
            options = [ "NOPASSWD" ];
          }
        ];
      }
    ];
  };
}
