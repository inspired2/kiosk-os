"""Validated kiosk configuration. Data is never evaluated as shell commands."""

from __future__ import annotations

import base64
import binascii
import copy
import ipaddress
import json
from pathlib import Path
import re
import struct
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


MAX_CONFIG_BYTES = 65536
DEFAULTS = {
    "homepage": "https://github.com/LennartKleymann/kiosk-os",
    "browser_mode": "kiosk",
    "locale": "en_US.UTF-8",
    "whitelist": [],
    "wallpaper": "",
    "removable_devices": True,
    "auto_install": False,
    "primary_keyboard_layout": "ru",
    "secondary_keyboard_layout": "us",
    "keyboard_switch": "win_space",
    "session_idle": 0,
    "session_warning": 60,
    "end_session_button": True,
    "dpms_idle": 0,
    "hide_mouse": 0,
    "display_on": "",
    "display_off": "",
    "reboot_at": "",
    "timezone": "Europe/Berlin",
    "popup_whitelist": [],
    "notifications": False,
    "notifications_whitelist": [],
    "camera": False,
    "camera_whitelist": [],
    "microphone": False,
    "microphone_whitelist": [],
    "sound": True,
    "connection": "wired",
    "dhcp": True,
    "ip": "",
    "netmask": "255.255.255.0",
    "gateway": "",
    "dns": [],
    "network_interface": "",
    "wifi_ssid": "",
    "wifi_password": "",
    "wifi_security": "wpa-psk",
    "hostname": "kiosk",
    "admin_ssh": False,
    "admin_ssh_key": "",
    "admin_ssh_port": 22,
    "kiosk_config": "",
    "config_fallback": "last_good",
    "config_log": "errors",
}

NETWORK_KEYS = frozenset({
    "connection", "dhcp", "ip", "netmask", "gateway", "dns",
    "network_interface", "wifi_ssid", "wifi_password", "wifi_security",
})
LOCAL_ONLY = NETWORK_KEYS | frozenset({
    "auto_install", "admin_ssh", "admin_ssh_key", "admin_ssh_port",
    "kiosk_config", "config_fallback", "config_log", "hostname",
})
PRIVATE_KEYS = frozenset({"wifi_password", "kiosk_config", "admin_ssh_key"})
POLICY_LISTS = frozenset({
    "whitelist", "popup_whitelist", "notifications_whitelist",
    "camera_whitelist", "microphone_whitelist",
})
ENUMS = {
    "browser_mode": {"kiosk", "fullscreen"},
    "keyboard_switch": {"win_space", "alt_shift", "ctrl_shift"},
    "connection": {"wired", "wifi"},
    "wifi_security": {"wpa-psk", "open"},
    "config_fallback": {"last_good", "local"},
    "config_log": {"errors", "info"},
}
INTEGER_RANGES = {
    "session_idle": (0, 10080), "session_warning": (5, 600),
    "dpms_idle": (0, 10080), "hide_mouse": (0, 3600),
    "admin_ssh_port": (1, 65535),
}
LEGACY_UNUSED = frozenset({
    "disable_navigation_bar", "disable_address_bar", "right_mouse_click",
    "shutdown_menu", "scheduled_action", "allow_popup_windows",
})
# The image checks the full packaged XKB list. This fallback also makes the
# standalone checker useful on a development machine without that package.
COMMON_LAYOUTS = frozenset({"ru", "us", "gb", "de", "fr", "es", "it", "ua", "by"})


class ConfigError(ValueError):
    """An error containing a key/line description, never the supplied value."""


def valid_host(host: str | None) -> bool:
    if not host:
        return False
    try:
        ipaddress.ip_address(host)
        return "%" not in host
    except ValueError:
        pass
    try:
        ascii_host = host.rstrip(".").encode("idna").decode("ascii")
    except UnicodeError:
        return False
    return len(ascii_host) <= 253 and all(
        re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", part)
        for part in ascii_host.split("."))


def parse(text: str, *, remote: bool = False) -> tuple[dict[str, str], list[str]]:
    if len(text.encode("utf-8")) > MAX_CONFIG_BYTES:
        raise ConfigError("configuration exceeds 64 KiB")
    values, warnings = {}, []
    for number, line in enumerate(text.lstrip("\ufeff").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not separator or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", key):
            raise ConfigError(f"line {number}: expected key=value")
        if key == "auto-install":
            key = "auto_install"
            warnings.append(f"line {number}: use auto_install instead of auto-install")
        if key not in DEFAULTS:
            label = "unsupported" if key in LEGACY_UNUSED else "unknown"
            warnings.append(f"line {number}: {label} key {key}; ignored")
            continue
        if remote and key in LOCAL_ONLY:
            warnings.append(f"line {number}: {key} is local-only; remote value ignored")
            continue
        if key in values:
            raise ConfigError(f"line {number}: duplicate key {key}")
        if any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ConfigError(f"line {number}: control character in {key}")
        if value[:1] in ("'", '"'):
            if len(value) < 2 or value[-1] != value[0]:
                if key == "locale":
                    warnings.append("unsupported locale; using en_US.UTF-8")
                    value = "en_US.UTF-8"
                else:
                    raise ConfigError(f"line {number}: unmatched quote in {key}")
            else:
                value = value[1:-1]
        values[key] = value
    if remote and not values.get("homepage"):
        raise ConfigError("remote configuration must contain homepage")
    return values, warnings


def http_url(value: str, key: str, *, empty: bool = False) -> str:
    if empty and not value:
        return value
    try:
        url = urlsplit(value)
        valid = url.scheme in ("http", "https") and valid_host(url.hostname)
        valid = valid and url.username is None and url.password is None
        valid = valid and not any(char.isspace() for char in value)
        if url.port is not None:
            valid = valid and 1 <= url.port <= 65535
    except ValueError:
        valid = False
    if not valid or len(value) > 4096:
        raise ConfigError(f"{key}: expected an HTTP(S) URL without embedded credentials")
    return value


def policy_list(value: str, key: str) -> list[str]:
    result = []
    for item in value.split("|"):
        item = item.strip()
        if not item:
            continue
        if (len(item) > 2048 or any(char.isspace() for char in item)
                or any(char in item for char in ('"', "'", "\\"))):
            raise ConfigError(f"{key}: invalid URL pattern")
        if "://" in item and item.split("://", 1)[0] not in {"http", "https"}:
            raise ConfigError(f"{key}: only HTTP(S) URL patterns are supported")
        if key != "whitelist":
            # Permission policies match the originating site, not a navigation
            # path. A bounded wildcard host is supported; a bare '*' is not.
            try:
                candidate = item.replace("[*.]", "wildcard.")
                origin = urlsplit(candidate)
                if (origin.scheme not in {"http", "https"} or not valid_host(origin.hostname)
                        or origin.username is not None or origin.password is not None
                        or origin.path not in {"", "/"} or origin.query or origin.fragment
                        or "*" in candidate or item.count("[*.]") > 1
                        or ("[*.]" in item and not item.split("://", 1)[1].startswith("[*.]"))):
                    raise ValueError
                if "[*.]" in item and not origin.hostname[len("wildcard."):].rstrip("."):
                    raise ValueError
                if origin.port is not None and not 1 <= origin.port <= 65535:
                    raise ValueError
            except ValueError:
                raise ConfigError(f"{key}: expected HTTP(S) site origins, optionally with a [*.] host") from None
        if item not in result:
            result.append(item)
    if len(result) > 128:
        raise ConfigError(f"{key}: at most 128 URL patterns are supported")
    return result


def xkb_layouts(path: Path | None = None) -> set[str]:
    if path is None or not path.is_file():
        return set(COMMON_LAYOUTS)
    import xml.etree.ElementTree as ET
    return {element.text for element in ET.parse(path).findall("./layoutList/layout/configItem/name")
            if element.text}


def validate(raw: dict[str, str], *, local: dict | None = None,
             layouts: set[str] | None = None) -> tuple[dict, list[str]]:
    values = copy.deepcopy(DEFAULTS)
    warnings = []
    for key, value in raw.items():
        if key not in DEFAULTS:
            raise ConfigError("unsupported key in validated input")
        if not isinstance(value, str):
            raise ConfigError(f"{key}: expected a string")
        if isinstance(DEFAULTS[key], bool):
            if value not in {"yes", "no"}:
                raise ConfigError(f"{key}: expected yes or no")
            values[key] = value == "yes"
        elif key in INTEGER_RANGES:
            low, high = INTEGER_RANGES[key]
            if not re.fullmatch(r"[0-9]{1,6}", value) or not low <= int(value) <= high:
                raise ConfigError(f"{key}: expected an integer from {low} to {high}")
            values[key] = int(value)
        elif key in POLICY_LISTS:
            values[key] = policy_list(value, key)
        elif key == "dns":
            try:
                values[key] = list(dict.fromkeys(str(ipaddress.ip_address(item))
                    for item in re.split(r"[,|\s]+", value) if item))
            except ValueError:
                raise ConfigError("dns: expected IP addresses") from None
            if any("%" in item for item in values[key]):
                raise ConfigError("dns: scoped IPv6 addresses are not supported")
            if len(values[key]) > 8:
                raise ConfigError("dns: at most eight addresses are supported")
        else:
            values[key] = value
    if local is not None:
        for key in LOCAL_ONLY:
            values[key] = copy.deepcopy(local[key])
    for key, options in ENUMS.items():
        if values[key] not in options:
            raise ConfigError(f"{key}: unsupported value")
    if values["locale"] not in {"ru_RU.UTF-8", "en_US.UTF-8"}:
        values["locale"] = "en_US.UTF-8"
        warnings.append("unsupported locale; using en_US.UTF-8")
    for key in ("homepage", "wallpaper", "kiosk_config"):
        http_url(values[key], key, empty=key != "homepage")
    available_layouts = layouts if layouts is not None else set(COMMON_LAYOUTS)
    for key in ("primary_keyboard_layout", "secondary_keyboard_layout"):
        if key == "secondary_keyboard_layout" and not values[key]:
            continue
        if values[key] not in available_layouts:
            raise ConfigError(f"{key}: layout is not available in this image")
    if values["primary_keyboard_layout"] == values["secondary_keyboard_layout"]:
        raise ConfigError("primary and secondary keyboard layouts must differ")
    for key in ("display_on", "display_off", "reboot_at"):
        if values[key] and not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", values[key]):
            raise ConfigError(f"{key}: expected HH:MM in 24-hour time")
    if bool(values["display_on"]) != bool(values["display_off"]):
        raise ConfigError("display_on and display_off must be configured together")
    if values["display_on"] and values["display_on"] == values["display_off"]:
        raise ConfigError("display_on and display_off must differ")
    timezone = values["timezone"]
    if not re.fullmatch(r"[A-Za-z0-9_+/-]+", timezone) or timezone.startswith("/") or ".." in timezone.split("/"):
        raise ConfigError("timezone: invalid zone name")
    try:
        ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError):
        raise ConfigError("timezone: zone is not available in this image") from None
    hostname = values["hostname"].lower()
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", hostname):
        raise ConfigError("hostname: expected one DNS label of 1–63 characters")
    values["hostname"] = hostname
    interface = values["network_interface"]
    if interface and not re.fullmatch(r"[A-Za-z0-9_.-]{1,15}", interface):
        raise ConfigError("network_interface: invalid interface name")
    for key in ("ip", "gateway"):
        if values[key]:
            try:
                values[key] = str(ipaddress.IPv4Address(values[key]))
            except ipaddress.AddressValueError:
                raise ConfigError(f"{key}: expected an IPv4 address") from None
    try:
        prefix = ipaddress.IPv4Network("0.0.0.0/" + values["netmask"]).prefixlen
    except (ipaddress.AddressValueError, ipaddress.NetmaskValueError):
        raise ConfigError("netmask: invalid IPv4 subnet mask") from None
    if not values["dhcp"]:
        if not values["ip"]:
            raise ConfigError("ip is required when dhcp=no")
        network = ipaddress.IPv4Network(f'{values["ip"]}/{prefix}', strict=False)
        address = ipaddress.IPv4Address(values["ip"])
        if (address.is_loopback or address.is_multicast or address.is_unspecified
                or (prefix < 31 and address in (network.network_address, network.broadcast_address))):
            raise ConfigError("ip: expected a usable address for the interface")
        if values["gateway"] and ipaddress.IPv4Address(values["gateway"]) not in network:
            raise ConfigError("gateway must be within the configured IPv4 subnet")
    if values["connection"] == "wifi":
        if not 1 <= len(values["wifi_ssid"].encode("utf-8")) <= 32:
            raise ConfigError("wifi_ssid: expected a name of 1–32 bytes")
        password = values["wifi_password"]
        if values["wifi_security"] == "wpa-psk":
            if not (8 <= len(password.encode("utf-8")) <= 63 or re.fullmatch(r"[0-9a-fA-F]{64}", password)):
                raise ConfigError("wifi_password: expected 8–63 bytes or a 64-digit hexadecimal PSK")
        elif password:
            raise ConfigError("wifi_password must be empty for an open Wi-Fi network")
    if values["admin_ssh"]:
        check_ssh_key(values["admin_ssh_key"])
    return values, warnings


def check_ssh_key(value: str) -> None:
    fields = value.split()
    allowed = {"ssh-ed25519", "ssh-rsa", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521"}
    if len(value) > 16384 or len(fields) < 2 or fields[0] not in allowed:
        raise ConfigError("admin_ssh_key: a supported SSH public key is required")
    try:
        blob = base64.b64decode(fields[1], validate=True)
        offset = 0

        def part():
            nonlocal offset
            length = struct.unpack(">I", blob[offset:offset + 4])[0]
            offset += 4
            if length > len(blob) - offset:
                raise ValueError
            value = blob[offset:offset + length]
            offset += length
            return value

        algorithm = part().decode("ascii")
        if algorithm != fields[0]:
            raise ValueError
        if algorithm == "ssh-ed25519":
            if len(part()) != 32:
                raise ValueError
        elif algorithm == "ssh-rsa":
            exponent, modulus = part(), part()
            if not 1 <= len(exponent) <= 8 or not 128 <= len(modulus) <= 1025:
                raise ValueError
        else:
            curve, point = part(), part()
            expected = algorithm.removeprefix("ecdsa-sha2-").encode()
            lengths = {b"nistp256": 65, b"nistp384": 97, b"nistp521": 133}
            if curve != expected or len(point) != lengths.get(curve) or point[:1] != b"\x04":
                raise ValueError
        if offset != len(blob):
            raise ValueError
    except (binascii.Error, ValueError, UnicodeError, struct.error):
        raise ConfigError("admin_ssh_key: invalid SSH public key") from None


def encode_value(value) -> str:
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, list):
        return "|".join(value)
    return str(value)


def as_text(values: dict, *, private: bool = False) -> str:
    def field(value):
        text = encode_value(value)
        # Quotes are delimiters only in this format; no backslash or shell
        # expansion occurs. Preserve significant whitespace in Wi-Fi secrets.
        if isinstance(value, str) and (text != text.strip() or text[:1] in ("'", '"')):
            return '"' + text + '"'
        return text
    return "".join(f"{key}={field(values[key])}\n" for key in DEFAULTS
                   if private or key not in PRIVATE_KEYS)


def public_values(values: dict) -> dict:
    return {key: copy.deepcopy(value) for key, value in values.items() if key not in PRIVATE_KEYS}


def redacted_values(values: dict) -> dict:
    return {key: ("[redacted]" if value else "") if key in PRIVATE_KEYS else copy.deepcopy(value)
            for key, value in values.items()}


def revalidate(values: dict, *, layouts: set[str] | None = None) -> dict:
    if not isinstance(values, dict) or set(values) != set(DEFAULTS):
        raise ConfigError("cached configuration has an incompatible schema")
    if any(type(values[key]) is not type(DEFAULTS[key]) for key in DEFAULTS):
        raise ConfigError("cached configuration has invalid value types")
    return validate({key: encode_value(value) for key, value in values.items()}, layouts=layouts)[0]
