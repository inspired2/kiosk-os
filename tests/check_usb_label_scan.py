#!/usr/bin/env python3
"""Exercise the shipped JSON writer and the actual USB scan without devices.

Pinned lsblk passes LABEL to libsmartcols' JSON writer unchanged. Native bytes
from that writer are served by a temporary lsblk stand-in, so this check tests
real subprocess decoding/JSON parsing without needing /sys or mounting media.
"""

import ctypes
import importlib.util
import json
import os
from pathlib import Path
import shlex
import sys
import tempfile
from unittest.mock import patch


def native_json(library, rows):
    lib = ctypes.CDLL(str(library))
    pointer, string, integer = ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int
    signatures = {
        "scols_new_table": ([], pointer),
        "scols_table_enable_json": ([pointer, integer], integer),
        "scols_table_set_name": ([pointer, string], integer),
        "scols_table_new_column": ([pointer, string, ctypes.c_double, integer], pointer),
        "scols_table_new_line": ([pointer, pointer], pointer),
        "scols_line_set_data": ([pointer, ctypes.c_size_t, string], integer),
        "scols_print_table_to_string": ([pointer, ctypes.POINTER(pointer)], integer),
        "scols_unref_table": ([pointer], None),
    }
    for name, (arguments, result) in signatures.items():
        function = getattr(lib, name)
        function.argtypes, function.restype = arguments, result
    libc = ctypes.CDLL(None)
    libc.free.argtypes, libc.free.restype = [pointer], None
    table, output = lib.scols_new_table(), pointer()
    assert table, "Cannot allocate native JSON table"
    try:
        assert lib.scols_table_enable_json(table, 1) == 0
        assert lib.scols_table_set_name(table, b"blockdevices") == 0
        for column in (b"NAME", b"TYPE", b"TRAN", b"FSTYPE", b"LABEL",
                       b"PARTTYPE", b"MAJ:MIN", b"MOUNTPOINTS"):
            assert lib.scols_table_new_column(table, column, 0, 0)
        for values in rows:
            line = lib.scols_table_new_line(table, None)
            assert line
            for index, value in enumerate(values):
                assert lib.scols_line_set_data(line, index, value) == 0
        assert lib.scols_print_table_to_string(table, ctypes.byref(output)) == 0
        return ctypes.string_at(output)
    finally:
        if output:
            libc.free(output)
        lib.scols_unref_table(table)


def main():
    script, library, facts_path = map(Path, sys.argv[1:])
    spec = importlib.util.spec_from_file_location("usb_label_native", script)
    usb = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(usb)

    # Legacy FAT volume labels may hold OEM/codepage bytes rather than UTF-8.
    labels = ["Фото 2026".encode("utf-8"), "ФОТО".encode("cp866"),
              "Снимки".encode("cp1251"), b"unrelated\xff", b"KIOSK_CFG"]
    filesystems = (b"exfat", b"vfat", b"vfat", b"ext4", b"vfat")
    rows = [(f"/dev/sd{letter}".encode(), b"disk", b"sata" if index == 3 else b"usb",
             filesystems[index], label, None, f"8:{16 * (index + 1)}".encode(), None)
            for index, (letter, label) in enumerate(zip("bcdef", labels))]
    payload = native_json(library, rows)
    assert all(label in payload for label in labels), "Native writer changed fixture bytes"
    try:
        payload.decode("utf-8")
    except UnicodeDecodeError:
        pass  # The previous strict text=True path fails on this native output.
    else:
        raise AssertionError("Fixture must reproduce non-UTF-8 device metadata")

    with tempfile.TemporaryDirectory(prefix="kiosk-label-check-") as temporary:
        directory = Path(temporary)
        data = directory / "lsblk.json"
        data.write_bytes(payload)
        executable = directory / "lsblk"
        executable.write_text(
            f"#!{sys.executable}\nimport os\n"
            f"with open({str(data)!r}, 'rb') as source:\n"
            "    os.write(1, source.read())\n", encoding="utf-8")
        executable.chmod(0o700)
        with patch.dict(os.environ, {"PATH": str(directory) + os.pathsep + os.environ.get("PATH", "")}):
            devices = usb.snapshot()
        assert [node["label"].encode("utf-8", "surrogateescape") for node in devices] == labels
        assert [node["name"] for _, node in usb.candidates(devices)] == [
            "/dev/sdb", "/dev/sdc", "/dev/sdd"]
        config = directory / "kiosk.conf"
        config.write_text("# Фото\nremovable_devices=no\n", encoding="utf-8")
        assert usb.settings(config)["removable_devices"] == "no"

    facts = json.loads(facts_path.read_text(encoding="utf-8"))
    assert set(facts) == {"live", "disk"}
    for name, configuration in facts.items():
        command = shlex.split(configuration["execStart"])
        assert command == [configuration["python"], str(script)], name
        assert "kiosk-config-fetcher.service" in configuration["requires"], name
    print("Native UTF-8/OEM label scan, reserved-device filtering and live/disk service checks passed")


if __name__ == "__main__":
    main()
