{ pkgs }:

let
  localConfig = pkgs.writeText "kiosk-diagnostics-test.conf" ''
    boot_diagnostics=yes
    connection=wired
    homepage=https://offline-check.invalid/?token=kiosk-vm-private
    wifi_password=kiosk-vm-private
    auto_install=no
  '';

  # Match the real ISO's 64 MiB FAT32 configuration volume. mtools populates
  # the fixture without a host mount; the guest must use the real FAT driver.
  configVolume = pkgs.runCommand "kiosk-diagnostics-fat32.img" {
    nativeBuildInputs = [ pkgs.dosfstools pkgs.mtools ];
  } ''
    export TZ=UTC
    export SOURCE_DATE_EPOCH=315532800
    truncate -s 64M "$out"
    mkfs.vfat --invariant -F 32 -n KIOSK_CFG "$out"
    cp ${localConfig} kiosk.conf
    chmod u+w kiosk.conf
    touch -t 198001010000 kiosk.conf
    mcopy -m -i "$out" kiosk.conf ::/kiosk.conf
    mtype -i "$out" ::/kiosk.conf > actual.conf
    cmp ${localConfig} actual.conf
  '';
in
pkgs.testers.runNixOSTest {
  name = "kiosk-boot-diagnostics-fat32";
  globalTimeout = 300;
  qemu.forceAccel = true;

  nodes.machine = { ... }: {
    imports = [
      ../modules/diagnostics.nix
      ../modules/config-fetcher.nix
    ];
    system.stateVersion = "24.11";
    networking.useDHCP = false;
    virtualisation.memorySize = 1024;
    virtualisation.cores = 2;

    # qemu-vm.nix's structured drives select virtio/scsi devices. Its public
    # qemu.options interface lets this test exercise real USB-storage events.
    # snapshot=on gives QEMU a writable overlay for the immutable Nix fixture.
    virtualisation.qemu.options = [
      "-device qemu-xhci,id=kiosk_cfg_usb"
      "-drive if=none,id=kiosk_cfg,file=${configVolume},format=raw,snapshot=on"
      "-device usb-storage,id=kiosk_cfg_device,bus=kiosk_cfg_usb.0,drive=kiosk_cfg,removable=on"
    ];
    boot.kernelModules = [ "usb_storage" "vfat" ];
    environment.systemPackages = [ pkgs.util-linux pkgs.dosfstools ];
    users.users.kiosk = { isNormalUser = true; };
    environment.etc."kiosk/version".text = "diagnostics-vm-test\n";
    environment.etc."kiosk/build-identity".text = builtins.toJSON {
      projectRevision = "diagnostics-vm-fixture";
    };

    # Hold the real config fetcher behind network-online until capture and
    # cleanup have finished. The driver releases the event, never a fixed
    # long sleep. Timing out is a test failure, not a way to open the gate.
    systemd.services.kiosk-test-network-gate = {
      wantedBy = [ "network-online.target" ];
      before = [ "network-online.target" ];
      after = [ "local-fs.target" ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        TimeoutStartSec = 145;
      };
      script = ''
        while [ ! -e /run/kiosk-test-release-network ]; do
          ${pkgs.coreutils}/bin/sleep 0.1
        done
      '';
    };
  };

  testScript = ''
    import datetime as dt
    import json

    state = "/run/kiosk-boot-diagnostics"
    device = "/dev/disk/by-label/KIOSK_CFG"
    collector = "kiosk-boot-diagnostics.service"
    gate = "kiosk-test-network-gate.service"
    fetcher = "kiosk-config-fetcher.service"

    def assert_network_is_held():
        assert machine.get_unit_info(gate)["ActiveState"] == "activating", \
            "network barrier must still be waiting for the explicit release event"
        assert machine.get_unit_info(fetcher)["ActiveState"] == "inactive", \
            "configuration must not run before network-online is released"
        machine.fail("test -e /etc/kiosk/config")

    try:
        start_all()

        with subtest("Boot preparation writes a real FAT report before network-online"):
            machine.wait_for_file(f"{state}/enabled", timeout=dt.timedelta(seconds=45))
            assert_network_is_held()
            machine.succeed(f"test -b {device}")
            assert machine.succeed(f"lsblk -dnro TRAN {device}").strip() == "usb"
            machine.succeed(f"test $(cat {state}/enabled) = yes")
            machine.succeed(f"cmp {state}/local-config ${localConfig}")
            assert machine.succeed(f"stat -c '%u:%a' {state}").strip() == "0:700"
            assert machine.succeed(f"stat -c '%u:%a' {state}/local-config").strip() == "0:600"
            assert machine.succeed(f"stat -c '%u:%a' {state}/enabled").strip() == "0:600"
            machine.fail(f"runuser -u kiosk -- cat {state}/local-config")

            filesystem = json.loads(machine.succeed(
                f"findmnt --json --target {state}/mount --output TARGET,FSTYPE,OPTIONS"
            ))["filesystems"][0]
            assert filesystem["target"] == f"{state}/mount"
            assert filesystem["fstype"] == "vfat"
            assert {"rw", "nosuid", "nodev", "noexec"} <= set(filesystem["options"].split(","))
            machine.succeed(f"findmnt -rn --source {device}")
            assert machine.succeed(
                f"stat -c '%u:%a' {state}/mount/KIOSK_DIAGNOSTICS"
            ).strip() == "0:700"
            # FAT synthesizes execute bits from its mount mask; it cannot
            # persist a POSIX 0600 mode. The report must still be root-only.
            machine.succeed(f"test -f {state}/mount/KIOSK_DIAGNOSTICS/boot.txt")
            owner, mode = machine.succeed(
                f"stat -c '%u:%a' {state}/mount/KIOSK_DIAGNOSTICS/boot.txt"
            ).strip().split(":")
            assert owner == "0" and int(mode, 8) & 0o077 == 0
            prepared = machine.succeed(f"cat {state}/mount/KIOSK_DIAGNOSTICS/boot.txt")
            assert "stage=prepared" in prepared
            assert "build_identity=" in prepared and "diagnostics-vm-fixture" in prepared
            assert "kiosk-vm-private" not in prepared

        with subtest("Production capture finishes all three snapshots and unmounts"):
            # Keep the production 0/30/90-second schedule unchanged. Wait for
            # either completion or failure so a failed unit gets useful logs.
            machine.wait_until_succeeds(
                f"systemctl show --property=ActiveState --value {collector} | "
                "grep -Eq '^(inactive|failed)$'",
                timeout=dt.timedelta(seconds=130),
            )
            info = machine.get_unit_info(collector)
            assert info["Result"] == "success", info["Result"]
            assert info["ExecMainStatus"] == "0", info["ExecMainStatus"]
            assert_network_is_held()
            machine.fail(f"findmnt -rn --source {device}")
            machine.fail(f"mountpoint -q {state}/mount")
            machine.fail(f"test -e {state}/mount-state")
            machine.succeed(f"cmp {state}/local-config ${localConfig}")
            machine.succeed(f"test $(cat {state}/enabled) = yes")

        with subtest("Report survives real FAT unmount and read-only remount"):
            machine.succeed(f"${pkgs.dosfstools}/bin/fsck.fat -n {device}")
            # The minimal VM need not have /mnt; the config fetcher that
            # normally creates its mountpoint is deliberately still held.
            machine.succeed("mkdir -p -m 0700 /mnt/kiosk-diagnostics-check")
            machine.succeed(
                f"${pkgs.util-linux.mount}/bin/mount -t vfat "
                f"-o ro,nosuid,nodev,noexec,uid=0,gid=0,umask=077 -- {device} "
                "/mnt/kiosk-diagnostics-check"
            )
            report_path = "/mnt/kiosk-diagnostics-check/KIOSK_DIAGNOSTICS/boot.txt"
            report = machine.succeed(f"cat {report_path}")
            assert report.startswith("KIOSK BOOT DIAGNOSTICS\nformat=1\n")
            assert "version=diagnostics-vm-test" in report
            assert "diagnostics-vm-fixture" in report
            assert "Capture complete." in report
            assert "Capture stopped." not in report
            assert report.count("=== snapshot target=") == 3
            for target in (0, 30, 90):
                assert f"=== snapshot target={target}s;" in report
            for section in ("service states", "kernel journal", "process names (no arguments)"):
                assert f"--- {section};" in report
            assert "kiosk-vm-private" not in report
            assert int(machine.succeed(f"stat -c %s {report_path}")) <= 1024 * 1024
            machine.succeed("cmp /mnt/kiosk-diagnostics-check/kiosk.conf ${localConfig}")
            machine.fail("test -n \"$(find /mnt/kiosk-diagnostics-check/KIOSK_DIAGNOSTICS "
                         "-maxdepth 1 -name '*.tmp' -print -quit)\"")
            machine.copy_from_machine(report_path, "diagnostics")
            machine.succeed("${pkgs.util-linux.mount}/bin/umount -- /mnt/kiosk-diagnostics-check")

        with subtest("Delayed config fetcher uses the retained private snapshot"):
            assert_network_is_held()
            machine.succeed("touch /run/kiosk-test-release-network")
            machine.wait_for_unit(fetcher, timeout=dt.timedelta(seconds=30))
            assert machine.get_unit_info(gate)["Result"] == "success", \
                "the network barrier must be released normally, not time out"
            machine.succeed("cmp /etc/kiosk/config ${localConfig}")
            machine.succeed("grep -Fx 'auto_install=no' /etc/kiosk/config")
            machine.succeed(
                f"journalctl --boot --no-pager -u {fetcher} | "
                "grep -F '[kiosk-config] Using local configuration snapshot'"
            )
            machine.fail(f"findmnt -rn --source {device}")
            machine.fail("mountpoint -q /mnt/kiosk-cfg")

    except Exception:
        # A successful best-effort service exit is never enough to pass this
        # test. Show the real mount/unit/journal evidence for any failed check.
        for command in (
            f"systemctl --no-pager -l status {collector} {gate} {fetcher}",
            f"journalctl --boot --no-pager -u {collector} -u {gate} -u {fetcher}",
            "systemctl list-jobs --no-pager",
            "findmnt --real --output TARGET,SOURCE,FSTYPE,OPTIONS",
            f"ls -ld {state} {state}/enabled {state}/local-config {state}/mount-state",
        ):
            try:
                status, output = machine.execute(command, timeout=dt.timedelta(seconds=10))
                print(f"Failure evidence ({status}): {command}\n{output}")
            except Exception as error:
                print(f"Could not collect failure evidence: {error}")
        raise
  '';
}
