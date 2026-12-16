#!/usr/bin/env python3
"""Check evaluated NixOS SSH wiring and the packaged daemon's effective policy.

Run only from the native Nix check. This never starts a listener, creates host
keys, edits accounts, or reads the machine's runtime kiosk configuration.
"""

from __future__ import annotations

import configparser
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys


KEY_FILE = "/run/kiosk-admin-ssh/authorized_keys"


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def read_unit(text):
    unit = configparser.ConfigParser(interpolation=None, strict=False)
    unit.optionxform = str
    unit.read_string(text)
    return unit


def check_configuration(name, facts):
    def check(condition, message):
        require(condition, f"{name}: {message}")

    check(facts["enabled"], "OpenSSH must be included in the image")
    check(not facts["socketActivated"], "socket activation bypasses the service gate")
    check(not facts["sshSocketDefined"] and not facts["sshSocketUnitDefined"],
          "an SSH socket must not be installed")
    check(facts["ports"] == [22], "the repaired service uses TCP port 22")
    check(facts["openFirewall"] and facts["firewallEnabled"]
          and 22 in facts["firewallTCPPorts"], "TCP port 22 must reach the opted-in daemon")
    check(not facts["authorizedKeysInHomedir"], "home-directory keys must not bypass kiosk.conf")
    check(facts["authorizedKeysFiles"] == [KEY_FILE], "only the runtime key file is trusted")
    check(facts["adminIsNormalUser"], "the admin login account must exist")
    check("multi-user.target" in facts["wantedBy"], "the gated service must be requested at boot")

    # This is NixOS's generated unit text, not the implementation's Nix source.
    unit = read_unit(facts["unitText"])
    for relation in ("Requires", "After"):
        dependencies = shlex.split(unit["Unit"].get(relation, ""))
        check("kiosk-config-fetcher.service" in dependencies,
              f"sshd must have {relation}=kiosk-config-fetcher.service")

    # NixOS 26.11 moved host-key generation out of sshd's startup script.
    # Its separate oneshot may run while admin_ssh=no; it cannot replace the
    # listener's configuration condition or supply administrator login keys.
    check(facts["generateHostKeys"] and bool(facts["hostKeyFiles"]),
          "missing host keys must be generated for both live and installed systems")
    check(bool(facts["hostKeygenUnitText"]), "the host-key generation unit must exist")
    for relation in ("Wants", "After"):
        dependencies = shlex.split(unit["Unit"].get(relation, ""))
        check("sshd-keygen.service" in dependencies,
              f"sshd must have {relation}=sshd-keygen.service")
    keygen = read_unit(facts["hostKeygenUnitText"])
    check(keygen["Service"].get("Type") == "oneshot",
          "host-key generation must be a separate oneshot service")

    service = unit["Service"]
    check(shlex.split(service.get("RuntimeDirectory", "")) == ["kiosk-admin-ssh"],
          "the key file needs its root-owned runtime directory")
    check(int(service.get("RuntimeDirectoryMode", "0"), 8) == 0o755,
          "admin must be able to traverse the public-key directory")
    check(service.get("RuntimeDirectoryPreserve", "no") == "no",
          "runtime keys must be removed when the service stops")
    check(service.get("User", "root") == "root",
          "the daemon and its startup condition must own the runtime directory")

    condition = shlex.split(service.get("ExecCondition", ""))
    check(bool(condition) and condition[0].startswith("/")
          and os.access(condition[0], os.X_OK),
          "the generated ExecCondition must reference a packaged executable")
    command = shlex.split(service.get("ExecStart", ""))
    check(bool(command) and command[0] == facts["sshdExecutable"],
          "the generated unit must run the checked OpenSSH daemon")
    check("-f" in command and command[command.index("-f") + 1] == "/etc/ssh/sshd_config",
          "the daemon must use the generated NixOS sshd configuration")

    expected = {
        "port": ["22"],
        "allowusers": ["admin"],
        "authenticationmethods": ["publickey"],
        "pubkeyauthentication": ["yes"],
        "passwordauthentication": ["no"],
        "kbdinteractiveauthentication": ["no"],
        "permitrootlogin": ["no"],
        "usepam": ["yes"],
        "authorizedkeysfile": [KEY_FILE],
    }
    # -G -T validates and prints configuration without listening or requiring
    # host keys. Check Match processing for admin, the kiosk user and root.
    for user in ("admin", "kiosk", "root"):
        connection = (f"user={user},host=kiosk-test,addr=192.0.2.10,"
                      "laddr=192.0.2.11,lport=22")
        result = subprocess.run(
            [facts["sshdExecutable"], "-G", "-T", "-C", connection,
             "-f", facts["sshdConfig"]],
            check=True, capture_output=True, text=True, timeout=15,
        )
        effective = {}
        for line in result.stdout.splitlines():
            key, separator, value = line.partition(" ")
            if separator:
                effective.setdefault(key.lower(), []).append(value.strip())
        for key, values in expected.items():
            check(effective.get(key) == values,
                  f"effective {key} for {user}: expected {values!r}, got {effective.get(key)!r}")
        check(set(effective.get("hostkey", [])) == set(facts["hostKeyFiles"]),
              "the daemon must use the host-key paths configured for generation")

    print(f"{name}: host-key ordering, rendered service and native OpenSSH admin-only public-key policy passed")


def main(argv=None):
    arguments = sys.argv[1:] if argv is None else argv
    if len(arguments) != 1:
        raise SystemExit("Usage: check_admin_ssh_nixos.py NIXOS_FACTS.json")
    configurations = json.loads(Path(arguments[0]).read_text(encoding="utf-8"))
    require(set(configurations) == {"live", "disk"}, "both live and disk configurations must be checked")
    for name, facts in sorted(configurations.items()):
        check_configuration(name, facts)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
