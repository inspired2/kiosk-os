"""Exercise policy publication, settings transitions and immutable lockdown."""

import importlib.util
import json
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / 'scripts/kiosk-browser-policy.py'
BASE = REPO / 'assets/kiosk-policy-base.json'
spec = importlib.util.spec_from_file_location('kiosk_browser_policy', SCRIPT)
policy_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(policy_module)


class BrowserPolicy(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.config = self.root / 'effective.json'
        self.managed = self.root / 'managed'
        self.managed.mkdir()
        self.output = self.managed / 'kiosk-policy.json'
        self.baseline = json.loads(BASE.read_text())

    def run_policy(self, config, *, installer=False):
        self.config.write_text(json.dumps(config))
        arguments = ['--installer'] if installer else []
        return subprocess.run(
            [sys.executable, str(SCRIPT), '--config', str(self.config),
             '--base', str(BASE), '--output', str(self.output), *arguments],
            capture_output=True, text=True, check=False,
        )

    def test_default_permissions_and_lockdown_survive_runtime_generation(self):
        result = self.run_policy({})
        self.assertEqual(result.returncode, 0, result.stderr)
        policy = json.loads(self.output.read_text())
        self.assertEqual(policy, self.baseline)
        self.assertEqual(policy['IncognitoModeAvailability'], 2)
        self.assertEqual(policy['DownloadRestrictions'], 3)
        self.assertEqual(policy['DeveloperToolsAvailability'], 2)
        self.assertEqual(policy['ExtensionInstallBlocklist'], ['*'])
        self.assertFalse(policy['TranslateEnabled'])
        self.assertFalse(policy['HomepageIsNewTabPage'])
        self.assertTrue(policy['ShowHomeButton'])
        self.assertNotIn('MaximumTabsPerBrowser', policy)
        self.assertNotIn('AudioOutputAllowed', policy)
        self.assertNotIn('DefaultSoundContentSetting', policy)
        self.assertEqual(stat.S_IMODE(self.output.stat().st_mode), 0o644)

    def test_allowed_sources_are_separate_from_allowed_navigation_destinations(self):
        config = {
            'whitelist': ['https://astrafoto.ru', 'https://oauth.vk.ru'],
            'popup_whitelist': ['https://astrafoto.ru', 'https://astrafoto.ru'],
            'notifications': False,
            'notifications_whitelist': ['https://astrafoto.ru'],
            'camera': False,
            'camera_whitelist': ['https://camera.example'],
            'microphone': True,
            'microphone_whitelist': ['https://speech.example'],
            'sound': False,
            # Effective config cannot inject arbitrary Chromium policies.
            'DeveloperToolsAvailability': 0,
            'IncognitoModeAvailability': 0,
        }
        result = self.run_policy(config)
        self.assertEqual(result.returncode, 0, result.stderr)
        policy = json.loads(self.output.read_text())
        self.assertEqual(policy['URLBlocklist'], ['*'])
        self.assertEqual(policy['URLAllowlist'], config['whitelist'])
        self.assertEqual(policy['DefaultPopupsSetting'], 2)
        self.assertEqual(policy['PopupsAllowedForUrls'], ['https://astrafoto.ru'])
        self.assertEqual(policy['DefaultNotificationsSetting'], 2)
        self.assertEqual(policy['NotificationsAllowedForUrls'], ['https://astrafoto.ru'])
        self.assertFalse(policy['VideoCaptureAllowed'])
        self.assertEqual(policy['VideoCaptureAllowedUrls'], ['https://camera.example'])
        self.assertTrue(policy['AudioCaptureAllowed'])
        self.assertEqual(policy['AudioCaptureAllowedUrls'], ['https://speech.example'])
        self.assertEqual(policy['DeveloperToolsAvailability'], 2)
        self.assertEqual(policy['IncognitoModeAvailability'], 2)

    def test_new_config_clears_previous_exceptions_and_known_legacy_file(self):
        first = {
            'notifications': True, 'camera': True, 'microphone': True,
            'whitelist': ['https://old.example'],
            'popup_whitelist': ['https://old.example'],
            'camera_whitelist': ['https://old.example'],
            'microphone_whitelist': ['https://old.example'],
            'notifications_whitelist': ['https://old.example'],
        }
        self.assertEqual(self.run_policy(first).returncode, 0)
        legacy = self.managed / 'kiosk-whitelist.json'
        legacy.write_text('{"URLAllowlist":["https://stale.example"]}')
        unrelated = self.managed / 'administrator.json'
        unrelated.write_text('{"UnrelatedPolicy":true}')
        result = self.run_policy({})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(self.output.read_text()), self.baseline)
        self.assertFalse(legacy.exists())
        self.assertEqual(unrelated.read_text(), '{"UnrelatedPolicy":true}')

    def test_installer_mode_requires_explicit_gate_and_normal_mode_restores_whitelist(self):
        config = {'whitelist': ['https://astrafoto.ru'], 'auto_install': True,
                  'installer': True}
        self.assertEqual(self.run_policy(config).returncode, 0)
        self.assertEqual(json.loads(self.output.read_text())['URLAllowlist'],
                         ['https://astrafoto.ru'])
        self.assertEqual(self.run_policy(config, installer=True).returncode, 0)
        policy = json.loads(self.output.read_text())
        self.assertEqual(policy['URLBlocklist'], ['*'])
        self.assertEqual(policy['URLAllowlist'], [
            'file:///etc/kiosk/installer.html',
            'http://localhost:8484',
            'http://127.0.0.1:8484',
        ])
        self.assertEqual(policy['IncognitoModeAvailability'], 2)
        self.assertFalse(policy['TranslateEnabled'])
        self.assertEqual(self.run_policy(config).returncode, 0)
        self.assertEqual(json.loads(self.output.read_text())['URLAllowlist'],
                         ['https://astrafoto.ru'])

    def test_installer_mode_is_restricted_even_without_customer_whitelist(self):
        self.assertEqual(self.run_policy({}, installer=True).returncode, 0)
        policy = json.loads(self.output.read_text())
        self.assertEqual(policy['URLBlocklist'], ['*'])
        self.assertEqual(policy['URLAllowlist'], policy_module.INSTALLER_URLS)

    def test_replaces_etc_symlink_without_modifying_store_source(self):
        source = self.root / 'nix-store-policy.json'
        original = BASE.read_bytes()
        source.write_bytes(original)
        source.chmod(0o444)
        self.output.symlink_to(source)
        result = self.run_policy({'camera': True})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.output.is_symlink())
        self.assertEqual(source.read_bytes(), original)
        self.assertTrue(json.loads(self.output.read_text())['VideoCaptureAllowed'])

    def test_json_serialization_does_not_interpret_url_data_as_policy(self):
        pattern = 'https://example.test/quote"and\\backslash'
        result = self.run_policy({'whitelist': [pattern]})
        self.assertEqual(result.returncode, 0, result.stderr)
        loaded = json.loads(self.output.read_text())
        self.assertEqual(loaded['URLAllowlist'], [pattern])
        self.assertEqual(loaded['DeveloperToolsAvailability'], 2)

    def test_invalid_input_does_not_replace_a_valid_policy_or_log_values(self):
        self.output.write_text('previous-policy')
        legacy = self.managed / 'kiosk-whitelist.json'
        legacy.write_text('previous-whitelist')
        cases = [
            [],
            {'camera': 'secret-value'},
            {'notifications': 1},
            {'sound': None},
            {'popup_whitelist': 'https://example.test'},
            {'microphone_whitelist': [23]},
            {'whitelist': ['']},
            {'whitelist': ['https://example.test\nsecret-value']},
        ]
        for config in cases:
            with self.subTest(config=config):
                result = self.run_policy(config)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.output.read_text(), 'previous-policy')
                self.assertEqual(legacy.read_text(), 'previous-whitelist')
                self.assertNotIn('secret-value', result.stderr)
                self.assertNotIn('secret-value', result.stdout)

    def test_failed_replace_keeps_previous_policy_and_removes_temporary_file(self):
        self.output.write_text('previous-policy')
        with mock.patch.object(policy_module.os, 'replace', side_effect=OSError('failure')):
            with self.assertRaises(OSError):
                policy_module.publish(self.baseline, self.output)
        self.assertEqual(self.output.read_text(), 'previous-policy')
        self.assertEqual(list(self.managed.iterdir()), [self.output])


if __name__ == '__main__':
    unittest.main()
