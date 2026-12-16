"""Exercise the SSH startup condition with real OpenSSH key validation."""

import base64
import contextlib
import importlib.util
import io
import os
from pathlib import Path
import shutil
import stat
import struct
import subprocess
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("kiosk_admin_ssh", ROOT / "scripts/kiosk-admin-ssh.py")
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)
KEYGEN = shutil.which("ssh-keygen")


def canonical(key):
    return " ".join(key.split()[:2])


def ssh_string(value):
    return struct.pack(">I", len(value)) + value


@unittest.skipUnless(KEYGEN, "ssh-keygen is required; the native Nix check provides it")
class AdminSSH(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture = tempfile.TemporaryDirectory(prefix="kiosk-ssh-key-fixtures-")
        cls.addClassCleanup(cls.fixture.cleanup)
        cls.keys = {}
        for name, kind, bits in (("first", "ed25519", None), ("second", "ed25519", None),
                                 ("rsa", "rsa", 2048), ("ecdsa256", "ecdsa", 256),
                                 ("ecdsa384", "ecdsa", 384), ("ecdsa521", "ecdsa", 521)):
            path = Path(cls.fixture.name) / name
            command = [KEYGEN, "-q", "-t", kind, "-N", "", "-C", "Test public key", "-f", str(path)]
            if bits is not None:
                command += ["-b", str(bits)]
            subprocess.run(command, check=True, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=15)
            cls.keys[name] = path.with_suffix(".pub").read_text().strip()

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="kiosk-admin-ssh-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.config = self.root / "kiosk.conf"
        self.state = self.root / "runtime"
        self.state.mkdir()
        self.state.chmod(0o755)
        self.authorized = self.state / MODULE.AUTHORIZED_KEYS

    def configuration(self, *names, **values):
        lines = ["admin_ssh=yes"]
        lines.extend(f"admin_ssh_key={self.keys[name]}" for name in (names or ("first",)))
        lines.extend(f"{key}={value}" for key, value in values.items())
        return "\n".join(lines) + "\n"

    def invoke(self, contents=None, *, ssh_keygen=KEYGEN):
        if contents is not None:
            self.config.write_bytes(contents if isinstance(contents, bytes) else contents.encode("utf-8"))
        error = io.StringIO()
        output = io.StringIO()
        with contextlib.redirect_stderr(error), contextlib.redirect_stdout(output):
            code = MODULE.main(["--config", str(self.config), "--state-dir", str(self.state),
                                "--ssh-keygen", ssh_keygen])
        self.assertEqual(output.getvalue(), "")
        return code, error.getvalue()

    def seed_old_keys(self):
        self.authorized.write_text(canonical(self.keys["second"]) + "\n")

    def test_enable_creates_readable_root_owned_public_keys_despite_restrictive_umask(self):
        original = os.umask(0o077)
        try:
            code, message = self.invoke(self.configuration())
        finally:
            os.umask(original)
        self.assertEqual(code, 0)
        self.assertEqual(self.authorized.read_text(), canonical(self.keys["first"]) + "\n")
        self.assertEqual(stat.S_IMODE(self.authorized.stat().st_mode), 0o644)
        self.assertEqual(self.authorized.stat().st_uid, os.geteuid())
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o755)
        self.assertIn("1 public key", message)
        self.assertNotIn(self.keys["first"].split()[1], message)

    def test_repeated_key_entries_authorize_two_distinct_administrators(self):
        self.assertEqual(self.invoke(self.configuration("first", "second"))[0], 0)
        self.assertEqual(self.authorized.read_text().splitlines(),
                         [canonical(self.keys["first"]), canonical(self.keys["second"])])

    def test_same_key_with_different_comments_is_deduplicated(self):
        key = canonical(self.keys["first"])
        code, message = self.invoke(f"admin_ssh=yes\nadmin_ssh_key={key} Alice\nadmin_ssh_key={key} Bob\n")
        self.assertEqual(code, 0)
        self.assertEqual(self.authorized.read_text(), key + "\n")
        self.assertIn("1 public key", message)

    def test_replacing_config_revokes_keys_no_longer_listed(self):
        self.assertEqual(self.invoke(self.configuration("first", "second"))[0], 0)
        self.assertEqual(self.invoke(self.configuration("second"))[0], 0)
        self.assertEqual(self.authorized.read_text(), canonical(self.keys["second"]) + "\n")

    def test_disabled_or_missing_switch_removes_old_keys(self):
        for contents in ("admin_ssh=no\n", f"admin_ssh_key={self.keys['first']}\n", "# disabled\n"):
            with self.subTest(contents=contents.splitlines()[0]):
                self.seed_old_keys()
                self.assertEqual(self.invoke(contents)[0], 1)
                self.assertFalse(self.authorized.exists())

    def test_missing_config_removes_old_keys(self):
        self.seed_old_keys()
        self.assertEqual(self.invoke()[0], 1)
        self.assertFalse(self.authorized.exists())

    def test_bom_crlf_whitespace_and_unrelated_settings(self):
        key = canonical(self.keys["first"]).replace(" ", "\t", 1)
        data = ("\ufeff# SSH configuration\r\n\tadmin_ssh = yes\r\n"
                f" admin_ssh_key = {key} Русский комментарий\r\n"
                "wifi_password=example-not-for-output\r\n").encode("utf-8")
        code, message = self.invoke(data)
        self.assertEqual(code, 0)
        self.assertEqual(self.authorized.read_text(), canonical(self.keys["first"]) + "\n")
        self.assertNotIn("example-not-for-output", message)

    def test_invalid_or_empty_key_among_valid_entries_disables_all(self):
        for value in ("", "not-a-public-key", "-----BEGIN OPENSSH PRIVATE KEY-----"):
            with self.subTest(value=value):
                self.seed_old_keys()
                code, message = self.invoke(self.configuration() + f"admin_ssh_key={value}\n")
                self.assertEqual(code, 1)
                self.assertIn("entry 2", message)
                self.assertFalse(self.authorized.exists())

    def test_enabled_without_key_is_rejected(self):
        self.assertEqual(self.invoke("admin_ssh=yes\n")[0], 1)
        self.assertFalse(self.authorized.exists())

    def test_unknown_or_repeated_switch_is_rejected(self):
        for extra in ("admin_ssh=maybe\n", "admin_ssh=no\n", "admin_ssh=yes\n"):
            with self.subTest(extra=extra):
                self.seed_old_keys()
                self.assertEqual(self.invoke(self.configuration() + extra)[0], 1)
                self.assertFalse(self.authorized.exists())
        self.assertEqual(self.invoke("admin_ssh=maybe\n")[0], 1)

    def test_missing_separator_is_rejected(self):
        self.seed_old_keys()
        self.assertEqual(self.invoke(self.configuration() + "admin_ssh_key omitted-equals\n")[0], 1)
        self.assertFalse(self.authorized.exists())

    def test_only_default_port_or_explicit_22_is_supported(self):
        self.assertEqual(self.invoke(self.configuration(admin_ssh_port="22"))[0], 0)
        for extra in ("admin_ssh_port=2222\n", "admin_ssh_port=\n", "admin_ssh_port=22\nadmin_ssh_port=22\n"):
            with self.subTest(extra=extra):
                self.seed_old_keys()
                code, message = self.invoke(self.configuration() + extra)
                self.assertEqual(code, 1)
                self.assertFalse(self.authorized.exists())
                self.assertIn("admin_ssh_port", message)

    def test_real_openssh_accepts_all_standard_public_key_formats(self):
        for name in ("first", "rsa", "ecdsa256", "ecdsa384", "ecdsa521"):
            with self.subTest(kind=name):
                self.assertEqual(self.invoke(self.configuration(name))[0], 0)
                self.assertEqual(self.authorized.read_text(), canonical(self.keys[name]) + "\n")

    def test_options_and_certificates_are_not_accepted_as_plain_keys(self):
        for value in ("restrict " + self.keys["first"],
                      'command="echo unsafe" ' + self.keys["first"],
                      self.keys["first"].replace("ssh-ed25519", "ssh-ed25519-cert-v01@openssh.com", 1)):
            with self.subTest(prefix=value.split()[0]):
                self.assertEqual(self.invoke(f"admin_ssh=yes\nadmin_ssh_key={value}\n")[0], 1)
                self.assertFalse(self.authorized.exists())

    def test_key_type_mismatch_corrupt_base64_and_trailing_wire_bytes_are_rejected(self):
        kind, data = canonical(self.keys["first"]).split()
        trailing = base64.b64encode(base64.b64decode(data) + b"unparsed").decode()
        for value in (f"ssh-rsa {data}", f"{kind} invalid!base64", f"{kind} {trailing}"):
            with self.subTest(kind=value.split()[0]):
                self.assertEqual(self.invoke(f"admin_ssh=yes\nadmin_ssh_key={value}\n")[0], 1)
                self.assertFalse(self.authorized.exists())

    def test_native_validator_rejects_bad_elliptic_curve_point_with_valid_framing(self):
        kind = "ecdsa-sha2-nistp256"
        raw = ssh_string(kind.encode()) + ssh_string(b"nistp256") + ssh_string(b"not-a-curve-point")
        value = kind + " " + base64.b64encode(raw).decode()
        self.assertEqual(MODULE.normalize_key(value), value)
        self.assertEqual(self.invoke(f"admin_ssh=yes\nadmin_ssh_key={value}\n")[0], 1)
        self.assertFalse(self.authorized.exists())

    def test_configuration_text_and_key_comments_are_never_executed_or_logged(self):
        marker = self.root / "executed"
        comment = f"$(touch {marker}); secret-comment"
        code, message = self.invoke(f"admin_ssh=yes\nadmin_ssh_key={canonical(self.keys['first'])} {comment}\n"
                                    f"unrelated=$(touch {marker})\n")
        self.assertEqual(code, 0)
        self.assertFalse(marker.exists())
        self.assertNotIn("secret-comment", self.authorized.read_text() + message)

    def test_maximum_key_count_is_bounded_even_for_duplicates(self):
        self.assertEqual(self.invoke(self.configuration(*(["first"] * MODULE.MAX_KEYS)))[0], 0)
        self.assertEqual(self.invoke(self.configuration(*(["first"] * (MODULE.MAX_KEYS + 1))))[0], 1)
        self.assertFalse(self.authorized.exists())

    def test_oversized_configuration_key_and_invalid_utf8_fail_closed(self):
        samples = (b"#" * (MODULE.MAX_CONFIG_BYTES + 1), b"admin_ssh=yes\n\xff",
                   (self.configuration() + "admin_ssh_key=" + "X" * (MODULE.MAX_KEY_BYTES + 1)).encode())
        for contents in samples:
            with self.subTest(size=len(contents)):
                self.seed_old_keys()
                self.assertEqual(self.invoke(contents)[0], 1)
                self.assertFalse(self.authorized.exists())

    def test_fifo_configuration_is_rejected_without_waiting_for_a_writer(self):
        os.mkfifo(self.config)
        self.seed_old_keys()
        self.assertEqual(self.invoke()[0], 1)
        self.assertFalse(self.authorized.exists())

    def test_validator_failure_and_timeout_clear_old_keys(self):
        self.seed_old_keys()
        self.assertEqual(self.invoke(self.configuration(), ssh_keygen=str(self.root / "missing-keygen"))[0], 1)
        self.assertFalse(self.authorized.exists())
        self.seed_old_keys()
        with mock.patch.object(MODULE.subprocess, "run", side_effect=subprocess.TimeoutExpired("ssh-keygen", 3)):
            self.assertEqual(self.invoke(self.configuration())[0], 1)
        self.assertFalse(self.authorized.exists())

    def test_relative_validator_path_is_not_searched_in_path(self):
        self.assertEqual(self.invoke(self.configuration(), ssh_keygen="ssh-keygen")[0], 1)
        self.assertFalse(self.authorized.exists())

    def test_unsafe_runtime_directory_modes_are_rejected(self):
        for mode in (0o777, 0o775, 0o700):
            with self.subTest(mode=oct(mode)):
                self.state.chmod(mode)
                self.assertEqual(self.invoke(self.configuration())[0], 1)
                self.assertFalse(self.authorized.exists())
        self.state.chmod(0o755)

    def test_runtime_directory_symlink_is_rejected_without_touching_its_target(self):
        target = self.root / "elsewhere"
        self.state.rename(target)
        expected = target / MODULE.AUTHORIZED_KEYS
        expected.write_text("do not replace")
        self.state.symlink_to(target, target_is_directory=True)
        self.assertEqual(self.invoke(self.configuration())[0], 1)
        self.assertEqual(expected.read_text(), "do not replace")

    def test_old_key_file_symlink_is_removed_without_following_it(self):
        target = self.root / "unrelated"
        target.write_text("do not change")
        self.authorized.symlink_to(target)
        self.assertEqual(self.invoke(self.configuration())[0], 0)
        self.assertFalse(self.authorized.is_symlink())
        self.assertEqual(target.read_text(), "do not change")
        self.assertEqual(self.authorized.read_text(), canonical(self.keys["first"]) + "\n")

    def test_failed_atomic_publication_leaves_no_authorized_or_temporary_keys(self):
        self.seed_old_keys()
        with mock.patch.object(MODULE.os, "replace", side_effect=OSError("publication failed")):
            self.assertEqual(self.invoke(self.configuration())[0], 1)
        self.assertEqual(list(self.state.iterdir()), [])

    def test_command_line_exit_status_is_usable_as_systemd_execcondition(self):
        self.config.write_text(self.configuration())
        command = [os.sys.executable, str(ROOT / "scripts/kiosk-admin-ssh.py"),
                   "--config", str(self.config), "--state-dir", str(self.state), "--ssh-keygen", KEYGEN]
        result = subprocess.run(command, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0)
        self.config.write_text("admin_ssh=no\n")
        result = subprocess.run(command, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 1)
        self.assertFalse(self.authorized.exists())


if __name__ == "__main__":
    unittest.main()
