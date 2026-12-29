{ pkgs }:

let
  endpoint = "http://127.0.0.1:18080/kiosk.conf?token=kiosk-cache-private";
  localConfig = autoInstall: pkgs.writeText "kiosk-cache-local-${autoInstall}.conf" ''
    connection=wired
    homepage=https://local.example.invalid/
    kiosk_config=${endpoint}
    auto_install=${autoInstall}
    boot_diagnostics=no
  '';
  firstRemote = pkgs.writeText "kiosk-cache-first-remote.conf" ''
    homepage=https://first.example.invalid/
    browser_mode=fullscreen
    locale=ru_RU.UTF-8
    removable_devices=yes
    whitelist=https://first.example.invalid
    auto_install=yes
    boot_diagnostics=yes
    kiosk_config=https://remote-must-not-replace-bootstrap.example.invalid/
  '';
  secondRemote = pkgs.writeText "kiosk-cache-second-remote.conf" ''
    homepage=https://second.example.invalid/
    browser_mode=kiosk
    locale=en_US.UTF-8
    removable_devices=no
    whitelist=https://second.example.invalid
  '';
  httpFixture = pkgs.writeText "kiosk-cache-http-fixture.py" ''
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from pathlib import Path
    from urllib.parse import urlsplit

    state = Path("/var/lib/kiosk-cache-test")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = urlsplit(self.path).path
            if path == "/health":
                status, body = 200, b"ready\n"
            elif path == "/kiosk.conf":
                status = int((state / "status").read_text().strip())
                body = (state / "response.conf").read_bytes()
            else:
                status, body = 404, b"not found\n"
            self.send_response(status)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            # The fixture must not copy the configuration URL into its journal.
            pass

    HTTPServer(("127.0.0.1", 18080), Handler).serve_forever()
  '';
in
pkgs.testers.runNixOSTest {
  name = "kiosk-config-cache-persistence";
  globalTimeout = 240;
  qemu.forceAccel = true;

  nodes.machine = { ... }: {
    imports = [ ../modules/config-fetcher.nix ];
    system.stateVersion = "24.11";
    networking.useDHCP = false;
    virtualisation.memorySize = 768;
    virtualisation.cores = 2;
    # /dev/vda is the test driver's persistent root disk. The additional
    # scratch disk is the local KIOSK_CFG volume, retained through reboot.
    virtualisation.emptyDiskImages = [ 64 ];
    boot.kernelModules = [ "vfat" ];

    environment.systemPackages = [ pkgs.util-linux pkgs.dosfstools ];
    users.users.kiosk = {
      isNormalUser = true;
      group = "kiosk";
    };
    users.groups.kiosk = {};
    users.users.kiosk-cache-outsider = {
      isSystemUser = true;
      group = "kiosk-cache-outsider";
    };
    users.groups.kiosk-cache-outsider = {};

    systemd.services.kiosk-cache-test-prepare = {
      description = "Prepare private config-cache VM fixtures";
      before = [ "kiosk-cache-test-http.service" "kiosk-config-fetcher.service" ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        UMask = "0077";
      };
      script = ''
        set -eu
        mkdir -p -m 0700 /var/lib/kiosk-cache-test /mnt/kiosk-cache-test
        if [ ! -e /var/lib/kiosk-cache-test/initialized ]; then
          ${pkgs.dosfstools}/bin/mkfs.vfat -F 32 -n KIOSK_CFG /dev/vdb
          ${pkgs.util-linux.mount}/bin/mount -t vfat -o umask=077 /dev/vdb /mnt/kiosk-cache-test
          cp ${localConfig "no"} /mnt/kiosk-cache-test/kiosk.conf
          ${pkgs.util-linux.mount}/bin/umount /mnt/kiosk-cache-test
          printf '%s\n' 503 > /var/lib/kiosk-cache-test/status
          cp ${firstRemote} /var/lib/kiosk-cache-test/response.conf
          touch /var/lib/kiosk-cache-test/initialized
        fi
        ${pkgs.systemd}/bin/udevadm trigger --action=change /sys/class/block/vdb
        ${pkgs.systemd}/bin/udevadm settle
        test -b /dev/disk/by-label/KIOSK_CFG
      '';
    };

    systemd.services.kiosk-cache-test-http = {
      description = "Controllable loopback HTTP configuration fixture";
      requires = [ "kiosk-cache-test-prepare.service" ];
      after = [ "kiosk-cache-test-prepare.service" ];
      before = [ "kiosk-config-fetcher.service" ];
      serviceConfig = {
        ExecStart = "${pkgs.python3}/bin/python3 ${httpFixture}";
        ExecStartPost = "${pkgs.curl}/bin/curl --fail --silent --output /dev/null --max-time 1 --retry 20 --retry-connrefused --retry-delay 1 --retry-max-time 25 http://127.0.0.1:18080/health";
        TimeoutStartSec = 30;
        UMask = "0077";
      };
    };

    systemd.services.kiosk-config-fetcher = {
      requires = [ "kiosk-cache-test-http.service" ];
      after = [ "kiosk-cache-test-http.service" ];
    };
  };

  testScript = ''
    import datetime as dt
    import json

    fetcher = "kiosk-config-fetcher.service"
    cache = "/var/lib/kiosk-config/last-good.json"
    config = "/etc/kiosk/config"
    endpoint = "${endpoint}"

    def effective():
        text = machine.succeed(f"cat {config}")
        return dict(line.split("=", 1) for line in text.splitlines()
                    if line and not line.startswith("#"))

    def assert_permissions():
        assert machine.succeed(f"stat -c '%U:%G:%a' {config}").strip() == "root:kiosk:640"
        assert machine.succeed("stat -c '%U:%G:%a' /var/lib/kiosk-config").strip() == "root:root:700"
        assert machine.succeed(f"stat -c '%U:%G:%a' {cache}").strip() == "root:root:600"
        machine.succeed(f"runuser -u kiosk -- test -r {config}")
        # A service-wide private umask must not make generated Chromium
        # policy unreadable to the browser's unprivileged user.
        machine.succeed("runuser -u kiosk -- test -r /etc/chromium/policies/managed/kiosk-whitelist.json")
        machine.fail(f"runuser -u kiosk -- test -r {cache}")
        machine.fail(f"runuser -u kiosk-cache-outsider -- test -r {config}")

    def restart_fetcher():
        machine.succeed(f"systemctl restart {fetcher}")
        machine.wait_for_unit(fetcher, timeout=dt.timedelta(seconds=45))

    try:
        machine.start(allow_reboot=True)
        machine.wait_for_unit(fetcher, timeout=dt.timedelta(seconds=60))

        with subtest("First offline boot uses the local configuration"):
            machine.succeed("test -b /dev/disk/by-label/KIOSK_CFG")
            assert effective()["homepage"] == "https://local.example.invalid/"
            assert effective()["auto_install"] == "no"
            machine.fail(f"test -e {cache}")

        with subtest("A successful HTTP response creates the private cache"):
            machine.succeed("printf '%s\\n' 200 > /var/lib/kiosk-cache-test/status")
            restart_fetcher()
            active = effective()
            assert active["homepage"] == "https://first.example.invalid/"
            assert active["locale"] == "ru_RU.UTF-8"
            assert active["auto_install"] == "no"
            assert active["boot_diagnostics"] == "no"
            assert active["kiosk_config"] == endpoint
            assert_permissions()
            saved = machine.succeed(f"cat {cache}")
            record = json.loads(saved)
            assert record["version"] == 1
            assert record["url"] == endpoint
            assert "homepage=https://first.example.invalid/" in record["config"]
            machine.fail("test -e /run/kiosk-config/pending.json")

        with subtest("A real reboot with HTTP 503 restores the cached settings"):
            machine.succeed("printf '%s\\n' 503 > /var/lib/kiosk-cache-test/status")
            machine.succeed("mount -t vfat -o umask=077 /dev/disk/by-label/KIOSK_CFG /mnt/kiosk-cache-test")
            # The current local value must win over the value at cache time.
            machine.succeed("cp ${localConfig "yes"} /mnt/kiosk-cache-test/kiosk.conf")
            machine.succeed("umount /mnt/kiosk-cache-test")
            # Rebuilding this file after reboot must require the persistent
            # cache, not an accidentally surviving previous effective file.
            machine.succeed(f"rm {config}")
            machine.succeed("touch /run/kiosk-cache-before-reboot")
            old_boot = machine.succeed("cat /proc/sys/kernel/random/boot_id").strip()
            machine.succeed("sync")
            machine.reboot()
            machine.wait_for_unit(fetcher, timeout=dt.timedelta(seconds=60))
            assert machine.succeed("cat /proc/sys/kernel/random/boot_id").strip() != old_boot
            machine.fail("test -e /run/kiosk-cache-before-reboot")
            active = effective()
            assert active["homepage"] == "https://first.example.invalid/"
            assert active["locale"] == "ru_RU.UTF-8"
            assert active["removable_devices"] == "yes"
            assert active["auto_install"] == "yes"
            assert active["boot_diagnostics"] == "no"
            assert active["kiosk_config"] == endpoint
            assert machine.succeed(f"cat {cache}") == saved
            assert_permissions()
            machine.succeed("mount -t vfat -o ro,umask=077 /dev/disk/by-label/KIOSK_CFG /mnt/kiosk-cache-test")
            machine.succeed("cmp /mnt/kiosk-cache-test/kiosk.conf ${localConfig "yes"}")
            machine.succeed("umount /mnt/kiosk-cache-test")

        with subtest("A later valid response replaces the previous cache"):
            machine.succeed("cp ${secondRemote} /var/lib/kiosk-cache-test/response.conf")
            machine.succeed("printf '%s\\n' 200 > /var/lib/kiosk-cache-test/status")
            restart_fetcher()
            active = effective()
            assert active["homepage"] == "https://second.example.invalid/"
            assert active["removable_devices"] == "no"
            assert active["auto_install"] == "yes"
            saved = machine.succeed(f"cat {cache}")
            assert "homepage=https://second.example.invalid/" in json.loads(saved)["config"]
            assert_permissions()

        with subtest("An HTTP 200 error page cannot replace the last good configuration"):
            machine.succeed("printf '%s\\n' '<html>temporary server error</html>' > /var/lib/kiosk-cache-test/response.conf")
            restart_fetcher()
            assert effective()["homepage"] == "https://second.example.invalid/"
            assert machine.succeed(f"cat {cache}") == saved
            assert_permissions()

        journal = machine.succeed(f"journalctl -b -u {fetcher} --no-pager -o cat")
        assert "kiosk-cache-private" not in journal
        assert "remote-must-not-replace-bootstrap" not in journal

    except Exception:
        for command in [
            "systemctl --failed --no-pager",
            "journalctl -b -u kiosk-config-fetcher -u kiosk-cache-test-prepare -u kiosk-cache-test-http --no-pager -n 100",
            "findmnt --real --output TARGET,SOURCE,FSTYPE,OPTIONS",
            "ls -ld /var/lib/kiosk-config /run/kiosk-config /etc/kiosk/config",
        ]:
            status, output = machine.execute(command)
            print(f"Failure evidence ({status}): {command}\\n{output}")
        raise
  '';
}
