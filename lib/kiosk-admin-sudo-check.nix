{ pkgs }:

pkgs.testers.runNixOSTest {
  name = "kiosk-admin-sudo";
  globalTimeout = 240;
  qemu.forceAccel = true;

  nodes.machine = { ... }: {
    # Use the production SSH gate and sudo/security settings. Only the
    # configuration provider is replaced with an isolated, generated fixture.
    imports = [ ../modules/admin.nix ../modules/security.nix ];
    system.stateVersion = "24.11";
    networking.useDHCP = false;
    virtualisation.memorySize = 512;
    virtualisation.cores = 1;

    users.users.kiosk = {
      isNormalUser = true;
      group = "kiosk";
    };
    users.groups.kiosk = {};
    users.users.outsider = { isNormalUser = true; };
    users.users.wheel-observer = {
      isNormalUser = true;
      extraGroups = [ "wheel" ];
    };

    environment.systemPackages = [ pkgs.openssh pkgs.util-linux ];
    systemd.services.kiosk-config-fetcher = {
      description = "Provide a private administrator SSH fixture";
      wantedBy = [ "multi-user.target" ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        UMask = "0077";
      };
      script = ''
        set -eu
        mkdir -p -m 0700 /run/kiosk-admin-sudo-test
        ${pkgs.openssh}/bin/ssh-keygen -q -t ed25519 -N "" \
          -f /run/kiosk-admin-sudo-test/key
        mkdir -p -m 0755 /etc/kiosk
        {
          printf 'admin_ssh=yes\n'
          printf 'admin_ssh_key=%s\n' "$(cat /run/kiosk-admin-sudo-test/key.pub)"
        } > /etc/kiosk/config
      '';
    };
  };

  testScript = ''
    import shlex

    start_all()
    machine.wait_for_unit("sshd.service")
    machine.wait_for_open_port(22)
    # Pin this isolated VM's generated host key before testing normal SSH.
    machine.succeed(
        "ssh-keyscan -t ed25519 127.0.0.1 > /run/kiosk-admin-sudo-test/known_hosts"
    )
    ssh = (
        "ssh -F /dev/null -o BatchMode=yes -o IdentitiesOnly=yes "
        "-o ConnectTimeout=5 -o StrictHostKeyChecking=yes "
        "-o UserKnownHostsFile=/run/kiosk-admin-sudo-test/known_hosts "
        "-i /run/kiosk-admin-sudo-test/key "
    )

    def remote(user, command):
        return ssh + user + "@127.0.0.1 " + shlex.quote(command)

    with subtest("authorized SSH admin opens a root login shell without a password"):
        assert machine.succeed(remote("admin", "id -un")).strip() == "admin"
        assert machine.succeed(remote("admin", "sudo -k -n -i id -u")).strip() == "0"
        assert machine.succeed(remote("admin", "sudo -k -n -i printenv HOME")).strip() == "/root"

    with subtest("the actual privileged wrappers exclude the browser account"):
        for binary in ("sudo", "sudoedit"):
            mode, owner, group = machine.succeed(
                "stat -Lc '%a %U %G' /run/wrappers/bin/" + binary
            ).strip().split()
            assert owner == "root" and group == "wheel"
            assert int(mode, 8) & 0o4000
            assert int(mode, 8) & 0o007 == 0
        for user in ("kiosk", "outsider"):
            assert machine.succeed("su - " + user + " -c 'id -un'").strip() == user
            machine.fail("su - " + user + " -c 'sudo -k -n -i id -u'")

    with subtest("wheel membership alone does not grant passwordless access"):
        assert machine.succeed("su - wheel-observer -c 'id -un'").strip() == "wheel-observer"
        machine.fail("su - wheel-observer -c 'sudo -k -n -i id -u'")

    with subtest("the same authorized key cannot log in as root or kiosk"):
        machine.fail(remote("root", "id -u"))
        machine.fail(remote("kiosk", "id -u"))
        # The pinned OpenSSH prints mixed-case directive names. Parse the
        # policy as key/value pairs, as the native SSH check does, and inspect
        # the same explicit configuration file used by the running service.
        effective = {}
        for line in machine.succeed("sshd -G -T -f /etc/ssh/sshd_config").splitlines():
            fields = line.split(None, 1)
            if len(fields) == 2:
                effective[fields[0].lower()] = fields[1].strip()
        for key, expected in {
            "passwordauthentication": "no",
            "kbdinteractiveauthentication": "no",
            "permitrootlogin": "no",
        }.items():
            assert effective.get(key) == expected, (
                f"sshd {key}: expected {expected!r}, got {effective.get(key)!r}"
            )

    with subtest("disabling admin_ssh still prevents a new SSH session"):
        machine.succeed("systemctl stop sshd.service")
        machine.succeed("printf 'admin_ssh=no\\n' > /etc/kiosk/config")
        machine.succeed("systemctl start sshd.service")
        assert machine.succeed("systemctl show -p ActiveState --value sshd.service").strip() == "inactive"
        machine.fail(remote("admin", "id -u"))
  '';
}
