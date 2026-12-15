"""Check installer policy/config handoff without touching disks or services."""

import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("installer_config_integration", ROOT / "scripts/kiosk-installer-api.py")
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


class InstallerConfiguration(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.marker = root / "installing"
        self.override = root / "override"
        self.override.write_text("installer")
        self.config = root / "effective.json"
        self.config.write_text(json.dumps({"homepage": "https://astrafoto.ru"}))
        for name, value in (("INSTALLING", self.marker), ("INSTALLER_OVERRIDE", self.override),
                            ("EFFECTIVE_CONFIG_FILE", self.config)):
            patcher = mock.patch.object(installer, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_running_installation_cannot_be_skipped(self):
        self.marker.touch()
        with mock.patch.object(installer.subprocess, "run") as run:
            with self.assertRaises(RuntimeError):
                installer.leave_installer()
        run.assert_not_called()
        self.assertTrue(self.override.exists())

    def test_failed_policy_restore_preserves_installer_mode(self):
        with mock.patch.object(installer.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "policy")):
            with self.assertRaises(subprocess.CalledProcessError):
                installer.leave_installer()
        self.assertTrue(self.override.exists())

    def test_policy_is_restored_before_installer_override_is_removed(self):
        def restore(command, **kwargs):
            self.assertTrue(self.override.exists())
            self.assertEqual(command, ["kiosk-browser-policy"])
        with mock.patch.object(installer.subprocess, "run", side_effect=restore):
            self.assertEqual(installer.leave_installer(), "https://astrafoto.ru")
        self.assertFalse(self.override.exists())

    def test_installation_copies_the_root_only_complete_configuration(self):
        with mock.patch.object(installer, "run") as run, \
             mock.patch.object(installer, "try_run"), \
             mock.patch.object(installer, "write_state"), \
             mock.patch.object(installer.os.path, "exists", return_value=True), \
             mock.patch("builtins.open", mock.mock_open(read_data="/nix/store/test-disk-system")):
            installer.install("/dev/testdisk")
        commands = [call.args[0] for call in run.call_args_list]
        self.assertIn("cp /run/kiosk/install.conf /mnt/kiosk-cfg-target/kiosk.conf", commands)
        self.assertNotIn("cp /etc/kiosk/config /mnt/kiosk-cfg-target/kiosk.conf", commands)


if __name__ == "__main__":
    unittest.main()
