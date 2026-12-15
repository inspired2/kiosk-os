#!/usr/bin/env python3
"""Apply validated local system settings without shell evaluation or secret argv.

The root config loader calls ``network`` before fetching remote settings, and
``system`` afterwards. Network and SSH values in this private JSON must have
been copied from local configuration only. ``firewall`` restores the narrow SSH
port gate after a NixOS firewall reload.
"""

import argparse
import base64
import binascii
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
import struct
import subprocess
import sys
import tempfile
import uuid


SERVICE = "kiosk-sshd.service"
CHAIN = "kiosk-ssh"
PROFILE_UUIDS = {kind: str(uuid.uuid5(uuid.NAMESPACE_URL,
    "https://github.com/inspired2/kiosk-os/network/" + kind))
    for kind in ("wired", "wifi")}
KEY_TYPES = {"ssh-ed25519", "ssh-rsa", "ecdsa-sha2-nistp256",
             "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521",
             "sk-ssh-ed25519@openssh.com", "sk-ecdsa-sha2-nistp256@openssh.com"}


class SettingsError(Exception):
    """An error safe to print without configuration values or credentials."""


class Paths:
    def __init__(self, root=Path("/")):
        self.root = Path(root)
        self.runtime = self.root / "run/kiosk"
        self.nm = self.root / "run/NetworkManager/system-connections"
        self.sysnet = self.root / "sys/class/net"
        self.zoneinfo = self.root / "etc/zoneinfo"
        self.localtime = self.root / "etc/localtime"
        self.ssh_config = self.runtime / "sshd_config"
        self.ssh_key = self.runtime / "ssh/authorized_keys"
        self.ssh_enabled = self.runtime / "ssh-enabled"
        self.host_key = self.root / "var/lib/kiosk/ssh/ssh_host_ed25519_key"


def command(*args, check=True, timeout=40):
    try:
        result = subprocess.run(args, capture_output=True, text=True,
            timeout=timeout, env={**os.environ, "LC_ALL": "C", "LANGUAGE": "C"})
    except (OSError, subprocess.TimeoutExpired):
        raise SettingsError(f"{Path(args[0]).name} could not complete") from None
    if check and result.returncode:
        # nmcli stderr can include credentials/profile details; never relay it.
        raise SettingsError(f"{Path(args[0]).name} failed (exit {result.returncode})")
    return result


def boolean(config, name, default=False):
    value = config.get(name, default)
    if type(value) is not bool:
        raise SettingsError(f"{name} must be a validated boolean")
    return value


def text(config, name, default=""):
    value = config.get(name, default)
    if not isinstance(value, str) or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise SettingsError(f"{name} must be a single line of text")
    return value


def atomic_write(path, data, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".kiosk-", dir=path.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data if isinstance(data, bytes) else data.encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def private_json(path, required_uid=0):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != required_uid or info.st_mode & 0o077:
                raise SettingsError("The settings file must be a root-owned private regular file")
            data = stream.read(1024 * 1024 + 1)
        if len(data) > 1024 * 1024:
            raise SettingsError("The settings file is too large")
        result = json.loads(data)
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise SettingsError("Cannot read the private settings file") from None
    if not isinstance(result, dict):
        raise SettingsError("The settings file must contain an object")
    return result


def keyfile_string(value):
    # GLib keyfile escaping, including spaces at either end of a passphrase.
    return value.replace("\\", "\\\\").replace(" ", "\\s")


def hostname(config):
    name = text(config, "hostname", "kiosk")
    if not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", name):
        raise SettingsError("hostname must be a single valid DNS label")
    return name.lower()


def network_profile(config, interface):
    kind = text(config, "connection", "wired")
    if kind not in PROFILE_UUIDS or not re.fullmatch(r"[A-Za-z0-9_.-]{1,15}", interface):
        raise SettingsError("Invalid network type or interface")
    dhcp = boolean(config, "dhcp", True)
    dns = config.get("dns", [])
    if not isinstance(dns, list) or not all(isinstance(item, str) for item in dns):
        raise SettingsError("dns must be a validated list")
    try:
        dns_addresses = [ipaddress.ip_address(item) for item in dns]
        if any("%" in item for item in dns):
            raise ValueError()
        address = None if dhcp else ipaddress.IPv4Interface(
            text(config, "ip") + "/" + text(config, "netmask", "255.255.255.0"))
        gateway_text = text(config, "gateway")
        gateway = ipaddress.IPv4Address(gateway_text) if gateway_text else None
        if address and (address.ip.is_multicast or address.ip.is_unspecified or
                        address.ip.is_loopback or (gateway and gateway not in address.network)):
            raise ValueError()
        if address and address.network.prefixlen < 31 and address.ip in (
                address.network.network_address, address.network.broadcast_address):
            raise ValueError()
    except ValueError:
        raise SettingsError("Invalid IPv4 address, netmask, gateway or DNS setting") from None

    lines = ["[connection]", "id=kiosk-" + kind, "uuid=" + PROFILE_UUIDS[kind],
             "type=" + ("802-3-ethernet" if kind == "wired" else "802-11-wireless"),
             "interface-name=" + interface, "autoconnect=true", "autoconnect-retries=0", ""]
    if kind == "wifi":
        ssid = text(config, "wifi_ssid")
        if not 1 <= len(ssid.encode("utf-8")) <= 32:
            raise SettingsError("Wi-Fi needs an SSID of 1 to 32 bytes")
        security = text(config, "wifi_security", "wpa-psk")
        if security not in ("wpa-psk", "open"):
            raise SettingsError("Unsupported Wi-Fi security mode")
        # The byte-list form avoids ambiguity for numeric SSIDs or INI syntax.
        lines += ["[wifi]", "mode=infrastructure", "ssid=" +
                  ";".join(str(byte) for byte in ssid.encode("utf-8")) + ";", ""]
        if security == "wpa-psk":
            password = text(config, "wifi_password")
            if not (8 <= len(password.encode("utf-8")) <= 63 or
                    re.fullmatch(r"[A-Fa-f0-9]{64}", password)):
                raise SettingsError("WPA-PSK needs an 8 to 63 byte passphrase or a 64 digit hex key")
            lines += ["[wifi-security]", "key-mgmt=wpa-psk",
                      "psk=" + keyfile_string(password), "psk-flags=0", ""]
    lines += ["[ipv4]", "method=" + ("auto" if dhcp else "manual")]
    if dhcp:
        lines += ["dhcp-hostname=" + hostname(config), "dhcp-timeout=25"]
    else:
        lines += ["address1=" + str(address)]
        if gateway:
            lines += ["gateway=" + str(gateway)]
    if dns_addresses:
        lines += ["ignore-auto-dns=true"]
        ipv4_dns = [str(ip) for ip in dns_addresses if ip.version == 4]
        if ipv4_dns:
            lines += ["dns=" + ";".join(ipv4_dns) + ";"]
    lines += ["", "[ipv6]", "method=auto", "may-fail=true"]
    if dns_addresses:
        lines += ["ignore-auto-dns=true"]
        ipv6_dns = [str(ip) for ip in dns_addresses if ip.version == 6]
        if ipv6_dns:
            lines += ["dns=" + ";".join(ipv6_dns) + ";"]
    return "\n".join(lines) + "\n"


def public_key(value):
    if not isinstance(value, str) or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise SettingsError("admin_ssh_key must contain one public key")
    parts = value.strip().split(None, 2)
    if len(parts) < 2 or parts[0] not in KEY_TYPES:
        raise SettingsError("admin_ssh requires a supported public key without key options")
    try:
        blob = base64.b64decode(parts[1], validate=True)
        size = struct.unpack(">I", blob[:4])[0]
        if size > 100 or blob[4:4 + size].decode("ascii") != parts[0]:
            raise ValueError()
    except (ValueError, binascii.Error, struct.error, UnicodeError):
        raise SettingsError("admin_ssh_key is not a valid public key") from None
    # ssh-keygen performs the full key-structure validation before enabling SSH.
    return " ".join(parts) + "\n"


def ssh_config(port, paths):
    if type(port) is not int or not 1 <= port <= 65535:
        raise SettingsError("admin_ssh_port must be between 1 and 65535")
    return "\n".join([
        f"Port {port}", "AddressFamily any", "ListenAddress 0.0.0.0", "ListenAddress ::",
        f"HostKey {paths.host_key}", f"PidFile {paths.runtime}/ssh/sshd.pid",
        "AllowUsers admin", "AuthenticationMethods publickey", "PubkeyAuthentication yes",
        "PasswordAuthentication no", "KbdInteractiveAuthentication no", "PermitEmptyPasswords no",
        "PermitRootLogin no", f"AuthorizedKeysFile {paths.ssh_key}", "StrictModes yes",
        "UsePAM yes", "PermitUserRC no", "AllowAgentForwarding no", "AllowTcpForwarding no",
        "AllowStreamLocalForwarding no", "X11Forwarding no", "PermitTunnel no",
        "LoginGraceTime 30", "MaxAuthTries 3", "PrintMotd no", "PrintLastLog no",
        "Subsystem sftp internal-sftp", "",
    ])


class Applier:
    def __init__(self, paths=None, run=command, required_uid=0):
        self.paths = paths or Paths()
        self.run = run
        self.required_uid = required_uid

    def choose_interface(self, config):
        kind = text(config, "connection", "wired")
        required_type = {"wired": "ethernet", "wifi": "wifi"}.get(kind)
        if required_type is None:
            raise SettingsError("Unsupported connection type")
        requested = text(config, "network_interface")
        if requested and not re.fullmatch(r"[A-Za-z0-9_.-]{1,15}", requested):
            raise SettingsError("Invalid network_interface")
        rows = self.run("nmcli", "-t", "--escape", "no", "-f", "DEVICE,TYPE,STATE",
                        "device", "status").stdout.splitlines()
        devices = []
        for row in rows:
            parts = row.split(":", 2)
            if len(parts) != 3:
                continue
            name, device_type, state = parts
            if (device_type != required_type or state == "unmanaged" or
                    not re.fullmatch(r"[A-Za-z0-9_.-]{1,15}", name)):
                continue
            if requested and requested != name:
                continue
            try:
                carrier = (self.paths.sysnet / name / "carrier").read_text().strip() == "1"
            except OSError:
                carrier = False
            devices.append((not state.startswith("connected"), not carrier, name))
        if not devices:
            raise SettingsError("No matching managed network interface is available")
        return min(devices)[2]

    def active_connections(self):
        rows = self.run("nmcli", "-t", "--escape", "no", "-f", "UUID,DEVICE",
                        "connection", "show", "--active").stdout.splitlines()
        result = []
        for row in rows:
            value, sep, device = row.partition(":")
            try:
                if sep and re.fullmatch(r"[A-Za-z0-9_.-]{1,15}", device):
                    result.append((str(uuid.UUID(value)), device))
            except ValueError:
                pass
        return result

    def apply_network(self, config):
        kind = text(config, "connection", "wired")
        interface = self.choose_interface(config)
        content = network_profile(config, interface).encode("utf-8")
        profile = self.paths.nm / ("kiosk-" + kind + ".nmconnection")
        previous = profile.read_bytes() if profile.is_file() else None
        active = self.active_connections()
        identity = PROFILE_UUIDS[kind]
        if previous == content and (identity, interface) in active:
            return {"network": "unchanged", "interface": interface}
        atomic_write(profile, content)
        try:
            if kind == "wifi":
                self.run("nmcli", "radio", "wifi", "on")
            self.run("nmcli", "connection", "load", str(profile))
            self.run("nmcli", "--wait", "30", "connection", "up", "uuid", identity,
                     "ifname", interface, timeout=35)
        except SettingsError:
            if previous is not None or active:
                if previous is not None:
                    atomic_write(profile, previous)
                    self.run("nmcli", "connection", "load", str(profile), check=False)
                else:
                    self.run("nmcli", "connection", "delete", "uuid", identity, check=False)
                    profile.unlink(missing_ok=True)
                for old_id, old_interface in active:
                    if old_interface == interface or old_id in PROFILE_UUIDS.values():
                        self.run("nmcli", "--wait", "15", "connection", "up", "uuid", old_id,
                                 "ifname", old_interface, check=False, timeout=20)
                raise SettingsError("Network activation failed; restoration of the previous connection was attempted") from None
            # Keep a first-boot profile so plugging a cable or restoring an AP
            # later can autoconnect without another reboot.
            raise SettingsError("Network is unavailable; the configured profile remains ready for autoconnect") from None
        for other_kind, other_id in PROFILE_UUIDS.items():
            if other_kind != kind:
                other = self.paths.nm / ("kiosk-" + other_kind + ".nmconnection")
                if other.is_file():
                    self.run("nmcli", "connection", "delete", "uuid", other_id, check=False)
                    other.unlink(missing_ok=True)
        return {"network": "connected", "interface": interface}

    def selected_zone(self, config):
        zone = text(config, "timezone", "Europe/Berlin")
        if (not zone or zone.startswith("/") or
                any(part in ("", ".", "..") for part in zone.split("/"))):
            raise SettingsError("Invalid timezone")
        try:
            root = self.paths.zoneinfo.resolve(strict=True)
            target = (self.paths.zoneinfo / zone).resolve(strict=True)
            if not target.is_file() or not target.is_relative_to(root):
                raise ValueError()
            with target.open("rb") as stream:
                if stream.read(4) != b"TZif":
                    raise ValueError()
        except (OSError, ValueError):
            raise SettingsError("The selected timezone is not available in the image") from None
        return self.paths.zoneinfo / zone

    def apply_timezone(self, config):
        target = self.selected_zone(config)
        temporary = self.paths.localtime.with_name(".kiosk-localtime")
        temporary.unlink(missing_ok=True)
        try:
            temporary.symlink_to(target)
            os.replace(temporary, self.paths.localtime)
        finally:
            temporary.unlink(missing_ok=True)

    def authorized_port(self):
        try:
            marker = self.paths.ssh_enabled
            info = marker.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != self.required_uid or info.st_mode & 0o022:
                return None
            value = marker.read_text(encoding="ascii").strip()
            port = int(value) if re.fullmatch(r"[0-9]{1,5}", value) else 0
            return port if 1 <= port <= 65535 else None
        except (OSError, UnicodeError):
            return None

    def apply_firewall(self):
        port = self.authorized_port()
        try:
            for tool in ("iptables", "ip6tables"):
                self.run(tool, "-w", "5", "-N", CHAIN, check=False)
                self.run(tool, "-w", "5", "-F", CHAIN)
                jump = self.run(tool, "-w", "5", "-C", "nixos-fw", "-j", CHAIN, check=False)
                if jump.returncode:
                    self.run(tool, "-w", "5", "-I", "nixos-fw", "1", "-j", CHAIN)
                if port is not None:
                    self.run(tool, "-w", "5", "-A", CHAIN, "-p", "tcp", "--dport", str(port), "-j", "ACCEPT")
        except SettingsError:
            for tool in ("iptables", "ip6tables"):
                self.run(tool, "-w", "5", "-F", CHAIN, check=False)
            raise

    def disable_ssh(self):
        self.paths.ssh_enabled.unlink(missing_ok=True)
        # Stop existing sessions even when firewall reconfiguration fails.
        try:
            self.apply_firewall()
        finally:
            try:
                self.run("systemctl", "stop", SERVICE)
            finally:
                self.paths.ssh_key.unlink(missing_ok=True)
                self.paths.ssh_config.unlink(missing_ok=True)

    def apply_ssh(self, config):
        if not boolean(config, "admin_ssh"):
            self.disable_ssh()
            return "disabled"
        try:
            key = public_key(config.get("admin_ssh_key", ""))
            port = config.get("admin_ssh_port", 22)
            daemon_config = ssh_config(port, self.paths)
            self.paths.runtime.mkdir(parents=True, exist_ok=True)
            fd, candidate = tempfile.mkstemp(prefix=".ssh-key-", dir=self.paths.runtime)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    stream.write(key)
                self.run("ssh-keygen", "-l", "-f", candidate)
            finally:
                Path(candidate).unlink(missing_ok=True)
            unchanged = (self.paths.ssh_key.is_file() and self.paths.ssh_config.is_file() and
                self.paths.ssh_key.read_text() == key and
                self.paths.ssh_config.read_text() == daemon_config and self.authorized_port() == port)
            if unchanged and self.run("systemctl", "is-active", "--quiet", SERVICE, check=False).returncode == 0:
                self.apply_firewall()
                return "unchanged"
            # sshd reads authorized_keys as the authenticating account. The
            # loader has umask 0077, so create traversable public-key parents
            # explicitly while keeping private JSON and host keys private.
            for directory in (self.paths.runtime, self.paths.ssh_key.parent):
                directory.mkdir(mode=0o755, parents=True, exist_ok=True)
                info = directory.lstat()
                if not stat.S_ISDIR(info.st_mode) or info.st_uid != self.required_uid:
                    raise SettingsError("The SSH public-key directory is not trusted")
                directory.chmod(0o755)
            atomic_write(self.paths.ssh_key, key, mode=0o644)
            atomic_write(self.paths.ssh_config, daemon_config)
            atomic_write(self.paths.ssh_enabled, str(port) + "\n")
            self.apply_firewall()
            self.run("systemctl", "restart", SERVICE)
            return "enabled"
        except SettingsError:
            self.disable_ssh()
            raise

    def apply_system(self, config):
        enabled = boolean(config, "admin_ssh")
        if not enabled:
            self.disable_ssh()
        name = hostname(config)
        self.selected_zone(config)
        self.run("hostnamectl", "set-hostname", name)
        self.apply_timezone(config)
        return {"hostname": name, "timezone": config.get("timezone", "Europe/Berlin"),
                "ssh": self.apply_ssh(config) if enabled else "disabled"}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("network", "system", "firewall"))
    parser.add_argument("--config", default="/run/kiosk/private.json")
    args = parser.parse_args(argv)
    try:
        if os.geteuid() != 0:
            raise SettingsError("System settings can only be applied by root")
        applier = Applier()
        if args.action == "firewall":
            applier.apply_firewall()
            result = {"ssh_port": applier.authorized_port()}
        else:
            config = private_json(args.config)
            result = (applier.apply_network(config) if args.action == "network"
                      else applier.apply_system(config))
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except SettingsError as error:
        print("[kiosk-system] " + args.action + ": " + str(error), file=sys.stderr)
        return 1
    except OSError:
        # Arbitrary OS exception strings can contain configuration values.
        print("[kiosk-system] Cannot apply " + args.action + "; check the configuration report and service journal",
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
