{ pkgs, kioskConfig }:

let
  cageService = kioskConfig.systemd.services.cage-tty1;
  cagePamName = cageService.serviceConfig.PAMName;
  childCgroupFile = "/run/${cageService.serviceConfig.RuntimeDirectory}/probe-child-cgroup";
  sessionProbe = pkgs.writeShellScript "kiosk-journal-session-probe" ''
    set -eu
    printf '%s\n' '[kiosk-probe] stdout marker'
    printf '%s\n' '[kiosk-probe] EGL initialization failed; https://session-private.invalid/?token=kiosk-session-private' >&2
    printf '%s\n' '[kiosk-probe] cannot open "/run/media/kiosk/Тест USB/личный файл.txt"' >&2
    ${pkgs.bash}/bin/bash -c '
      set -eu
      while IFS= read -r cgroup; do
        printf "%s\n" "$cgroup"
      done < /proc/self/cgroup > "$RUNTIME_DIRECTORY/probe-child-cgroup"
      printf "%s\n" "[kiosk-probe] child stderr marker" >&2
      while [ ! -e /run/kiosk-test-release-session ]; do
        ${pkgs.coreutils}/bin/sleep 0.1
      done
    ' &
    wait "$!"
  '';
  unrelatedProbe = pkgs.writeShellScript "kiosk-journal-unrelated-probe" ''
    printf '%s\n' '[kiosk-unrelated-probe] must not enter the boot report'
  '';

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
    users.users.kiosk = {
      isNormalUser = true;
      home = kioskConfig.users.users.kiosk.home;
      group = kioskConfig.users.users.kiosk.group;
    };
    users.groups.${kioskConfig.users.users.kiosk.group} = {};
    users.users.kiosk-config-outsider = {
      isSystemUser = true;
      group = "kiosk-config-outsider";
    };
    users.groups.kiosk-config-outsider = {};
    environment.etc."kiosk/version".text = "diagnostics-vm-test\n";
    environment.etc."kiosk/build-identity".text = builtins.toJSON {
      projectRevision = "diagnostics-vm-fixture";
    };

    # Exercise the production journald/PAM/TTY setup without starting a
    # compositor or importing the kiosk's network/configuration dependencies.
    # A test-specific tag or PAM stack could hide the unit-to-scope log loss.
    security.pam.services.${cagePamName}.text =
      kioskConfig.security.pam.services.${cagePamName}.text;
    systemd.services.kiosk-test-session-probe = {
      wantedBy = [ "multi-user.target" ];
      after = [
        "systemd-logind.service"
        "systemd-user-sessions.service"
        "getty@tty1.service"
      ];
      wants = [ "systemd-logind.service" ];
      inherit (cageService) conflicts environment;
      unitConfig = {
        inherit (cageService.unitConfig) ConditionPathExists;
      };
      serviceConfig = cageService.serviceConfig // {
        ExecStart = "${sessionProbe}";
        Restart = "no";
      };
    };
    systemd.services.kiosk-test-unrelated-probe = {
      wantedBy = [ "multi-user.target" ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        User = cageService.serviceConfig.User;
        ExecStart = "${unrelatedProbe}";
        StandardOutput = "journal";
        StandardError = "journal";
        SyslogIdentifier = "kiosk-unrelated-probe";
      };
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
    import re

    state = "/run/kiosk-boot-diagnostics"
    device = "/dev/disk/by-label/KIOSK_CFG"
    collector = "kiosk-boot-diagnostics.service"
    gate = "kiosk-test-network-gate.service"
    fetcher = "kiosk-config-fetcher.service"
    probe = "kiosk-test-session-probe.service"
    unrelated = "kiosk-test-unrelated-probe.service"
    child_marker = "[kiosk-probe] child stderr marker"
    unrelated_marker = "[kiosk-unrelated-probe] must not enter the boot report"

    def journal_records(tag):
        output = machine.succeed(
            "journalctl --boot --no-pager --output=json "
            f"_TRANSPORT=stdout SYSLOG_IDENTIFIER={tag}"
        )
        return [json.loads(line) for line in output.splitlines() if line.strip()]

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

        with subtest("Production PAM session output is scoped and independently tagged"):
            machine.wait_for_unit(probe, timeout=dt.timedelta(seconds=15))
            machine.wait_for_unit(unrelated, timeout=dt.timedelta(seconds=15))
            machine.wait_until_succeeds(
                "journalctl --boot --no-pager --output=cat "
                "_TRANSPORT=stdout SYSLOG_IDENTIFIER=kiosk-session | "
                f"grep -Fx '{child_marker}'",
                timeout=dt.timedelta(seconds=15),
            )
            entries = journal_records("kiosk-session")
            child_entries = [entry for entry in entries if entry.get("MESSAGE") == child_marker]
            assert child_entries, "the real child must write to the inherited production journal stream"
            # Inherited stream metadata can describe the stream's creator.
            # Read the child's own cgroup instead of assuming journal fields
            # are refreshed after PAM moves processes to their session scope.
            child_cgroup = machine.succeed("cat ${childCgroupFile}")
            assert re.search(r"/session-[^/\n]+\.scope(?:/|\n|$)", child_cgroup), child_cgroup
            machine.wait_until_succeeds(
                "journalctl --boot --no-pager --output=cat "
                "_TRANSPORT=stdout SYSLOG_IDENTIFIER=kiosk-unrelated-probe | "
                f"grep -Fx '{unrelated_marker}'",
                timeout=dt.timedelta(seconds=15),
            )
            unrelated_entries = journal_records("kiosk-unrelated-probe")
            assert any(entry.get("MESSAGE") == unrelated_marker for entry in unrelated_entries), \
                "the excluded same-user record must actually exist in the journal"
            assert_network_is_held()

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
            assert "--- kiosk session output;" in report
            for marker in ("[kiosk-probe] stdout marker", child_marker,
                           "[kiosk-probe] EGL initialization failed", "[kiosk-probe] cannot open"):
                assert marker in report, marker
            for private in ("session-private.invalid", "kiosk-session-private",
                            "/run/media/kiosk/Тест USB", "личный файл.txt"):
                assert private not in report, private
            assert unrelated_marker not in report
            assert "kiosk-vm-private" not in report
            assert int(machine.succeed(f"stat -c %s {report_path}")) <= 1024 * 1024
            machine.succeed("cmp /mnt/kiosk-diagnostics-check/kiosk.conf ${localConfig}")
            machine.fail("test -n \"$(find /mnt/kiosk-diagnostics-check/KIOSK_DIAGNOSTICS "
                         "-maxdepth 1 -name '*.tmp' -print -quit)\"")
            machine.copy_from_machine(report_path, "diagnostics")
            machine.succeed("${pkgs.util-linux.mount}/bin/umount -- /mnt/kiosk-diagnostics-check")
            machine.succeed("touch /run/kiosk-test-release-session")
            machine.wait_until_succeeds(
                f"test $(systemctl show --property=ActiveState --value {probe}) = inactive",
                timeout=dt.timedelta(seconds=10),
            )
            assert machine.get_unit_info(probe)["Result"] == "success"

        with subtest("Delayed config fetcher uses the retained private snapshot"):
            assert_network_is_held()
            machine.succeed("touch /run/kiosk-test-release-network")
            machine.wait_for_unit(fetcher, timeout=dt.timedelta(seconds=30))
            assert machine.get_unit_info(gate)["Result"] == "success", \
                "the network barrier must be released normally, not time out"
            assert machine.succeed(
                "stat -c '%U:%G:%a' /etc/kiosk/config"
            ).strip() == "root:kiosk:640"
            machine.succeed("runuser -u kiosk -- cmp /etc/kiosk/config ${localConfig}")
            assert machine.succeed(
                "runuser -u kiosk-config-outsider -- id -un"
            ).strip() == "kiosk-config-outsider"
            machine.fail("runuser -u kiosk-config-outsider -- cat /etc/kiosk/config")
            for user in ("kiosk", "kiosk-config-outsider"):
                # The redirection must happen after runuser drops privileges.
                # Opening for append tests actual write permission without
                # changing the file even if a regression makes it writable.
                machine.fail(
                    f"runuser -u {user} -- ${pkgs.bash}/bin/bash "
                    "-c 'exec 3>> /etc/kiosk/config'"
                )
            assert machine.succeed(f"stat -c '%u:%a' {state}").strip() == "0:700"
            assert machine.succeed(f"stat -c '%u:%a' {state}/local-config").strip() == "0:600"
            machine.succeed(f"cmp {state}/local-config ${localConfig}")
            machine.fail(f"runuser -u kiosk -- cat {state}/local-config")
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
            f"systemctl --no-pager -l status {collector} {gate} {fetcher} {probe} {unrelated}",
            f"journalctl --boot --no-pager -u {collector} -u {gate} -u {fetcher}",
            "journalctl --boot --no-pager --output=json _TRANSPORT=stdout SYSLOG_IDENTIFIER=kiosk-session",
            "journalctl --boot --no-pager --output=json _TRANSPORT=stdout SYSLOG_IDENTIFIER=kiosk-unrelated-probe",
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
