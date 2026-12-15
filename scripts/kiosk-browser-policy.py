#!/usr/bin/env python3
"""Publish the kiosk's Chromium policies from the validated effective config.

The compiled baseline and runtime generator share the same JSON source. Only
the explicitly supported runtime keys below can change policies. The existing
policy remains intact if loading, validation or temporary-file writing fails.
"""

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile


DEFAULT_BASE = Path(__file__).resolve().parent.parent / 'assets/kiosk-policy-base.json'
DEFAULT_CONFIG = Path('/run/kiosk/effective.json')
DEFAULT_OUTPUT = Path('/etc/chromium/policies/managed/kiosk-policy.json')
INSTALLER_URLS = [
    'file:///etc/kiosk/installer.html',
    'http://localhost:8484',
    'http://127.0.0.1:8484',
]


def boolean(config, name, default):
    value = config.get(name, default)
    if type(value) is not bool:
        raise ValueError(f'{name} must be a boolean in the effective configuration')
    return value


def patterns(config, name):
    value = config.get(name, [])
    if not isinstance(value, list) or not all(
        isinstance(item, str) and item and not any(ord(c) < 32 for c in item)
        for item in value
    ):
        raise ValueError(f'{name} must be an array of nonempty URL patterns')
    # Preserve the administrator's order while removing exact duplicates.
    return list(dict.fromkeys(value))


def build_policy(config, base_policy, *, installer=False):
    if not isinstance(config, dict):
        raise ValueError('effective configuration must be a JSON object')
    if not isinstance(base_policy, dict):
        raise ValueError('baseline policy must be a JSON object')

    policy = dict(base_policy)
    policy.update({
        # These patterns identify the originating page that opens a popup.
        # Navigation destinations are separately limited by URLAllowlist.
        'DefaultPopupsSetting': 2,
        'PopupsAllowedForUrls': patterns(config, 'popup_whitelist'),
        'DefaultNotificationsSetting': 1 if boolean(config, 'notifications', False) else 2,
        'NotificationsAllowedForUrls': patterns(config, 'notifications_whitelist'),
        # True permits a user prompt; allowlisted origins are granted access
        # without a prompt even when the general setting is false.
        'VideoCaptureAllowed': boolean(config, 'camera', False),
        'VideoCaptureAllowedUrls': patterns(config, 'camera_whitelist'),
        'AudioCaptureAllowed': boolean(config, 'microphone', False),
        'AudioCaptureAllowedUrls': patterns(config, 'microphone_whitelist'),
    })
    # This mode is selected only by the root installer gate after live-media
    # detection. A config value, including auto_install, cannot enable it.
    allowed = list(INSTALLER_URLS) if installer else patterns(config, 'whitelist')
    policy['URLBlocklist'] = ['*'] if allowed else []
    policy['URLAllowlist'] = allowed

    # Chromium on Linux has no AudioOutputAllowed policy; sound=no is applied
    # by the browser launcher with --mute-audio. Validate its type here too.
    boolean(config, 'sound', True)
    return policy


def publish(policy, output):
    output = Path(output)
    output.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode='w', encoding='utf-8', dir=output.parent,
            prefix='.kiosk-policy-', suffix='.tmp', delete=False,
        ) as stream:
            temporary = Path(stream.name)
            json.dump(policy, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write('\n')
            stream.flush()
            os.fchmod(stream.fileno(), 0o644)
            os.fsync(stream.fileno())
        # Replace the /etc symlink itself, never its Nix-store target.
        os.replace(temporary, output)
        temporary = None
        # Older images generated a second file with overlapping URL policies.
        # Delete only that known legacy file after the replacement succeeded.
        legacy = output.parent / 'kiosk-whitelist.json'
        if legacy != output:
            legacy.unlink(missing_ok=True)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=DEFAULT_CONFIG)
    parser.add_argument('--base', type=Path, default=DEFAULT_BASE)
    parser.add_argument('--output', type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument('--installer', action='store_true',
                        help='root installer gate: allow only the local installer and API')
    args = parser.parse_args(argv)
    try:
        config = json.loads(args.config.read_text(encoding='utf-8'))
        baseline = json.loads(args.base.read_text(encoding='utf-8'))
        publish(build_policy(config, baseline, installer=args.installer), args.output)
    except (OSError, ValueError, TypeError) as error:
        # Do not log configuration values or source URLs, which may contain
        # credentials. The key/type description is enough to locate a mistake.
        if isinstance(error, (json.JSONDecodeError, OSError)):
            message = 'could not read or publish the browser policy'
        else:
            message = str(error)
        print(f'[kiosk-policy] {message}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
