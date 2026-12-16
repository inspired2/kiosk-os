{ pkgs, configurations }:

let
  # Read the evaluated NixOS configuration and rendered unit, rather than the
  # module source. Referencing these small outputs does not build an ISO or
  # either system's complete closure.
  facts = builtins.mapAttrs (_: config: {
    enabled = config.services.openssh.enable;
    socketActivated = config.services.openssh.startWhenNeeded;
    sshSocketDefined = config.systemd.sockets ? sshd;
    sshSocketUnitDefined = builtins.hasAttr "sshd.socket" config.systemd.units;
    ports = config.services.openssh.ports;
    openFirewall = config.services.openssh.openFirewall;
    firewallEnabled = config.networking.firewall.enable;
    firewallTCPPorts = config.networking.firewall.allowedTCPPorts;
    authorizedKeysInHomedir = config.services.openssh.authorizedKeysInHomedir;
    authorizedKeysFiles = config.services.openssh.authorizedKeysFiles;
    generateHostKeys = config.services.openssh.generateHostKeys;
    hostKeyFiles = map (key: key.path) config.services.openssh.hostKeys;
    hostKeygenUnitText =
      if builtins.hasAttr "sshd-keygen.service" config.systemd.units
      then config.systemd.units."sshd-keygen.service".text
      else "";
    adminIsNormalUser = config.users.users.admin.isNormalUser;
    sshdExecutable = "${config.services.openssh.package}/bin/sshd";
    sshdConfig = config.environment.etc."ssh/sshd_config".source;
    unitText = config.systemd.units."sshd.service".text;
    wantedBy = config.systemd.services.sshd.wantedBy;
  }) configurations;
  factsFile = pkgs.writeText "kiosk-admin-ssh-nixos-facts.json" (builtins.toJSON facts);
in
pkgs.runCommand "kiosk-admin-ssh-check" {
  nativeBuildInputs = [ pkgs.python3 pkgs.openssh ];
} ''
  mkdir -p source/scripts source/tests
  cp ${../scripts/kiosk-admin-ssh.py} source/scripts/kiosk-admin-ssh.py
  cp ${../tests/test_admin_ssh.py} source/tests/test_admin_ssh.py
  export PYTHONDONTWRITEBYTECODE=1

  # Includes repeated admin_ssh_key entries, validation of actual public keys,
  # opt-in behavior and removal of stale runtime authorization.
  ${pkgs.python3}/bin/python3 -m unittest discover -s source/tests -p test_admin_ssh.py -v
  ${pkgs.python3}/bin/python3 ${../tests/check_admin_ssh_nixos.py} ${factsFile}

  mkdir -p "$out"
  cp ${factsFile} "$out/nixos-facts.json"
  printf 'Runtime SSH key tests, host-key service ordering and live/disk native OpenSSH policy checks passed.\n' > "$out/result.txt"
''
