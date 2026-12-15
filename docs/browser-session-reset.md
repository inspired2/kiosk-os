# Fresh customer browser sessions

This describes the current configurable-controls build. It preserves the earlier
fix for selected photos remaining on astrafoto.ru after the last window closed,
and adds native Finish session and idle-warning controls.

## Original cause and retained fix

The earlier launcher requested `--incognito` while managed policy disabled it,
and reused Chromium's default profile in `/home/kiosk/.config/chromium`. A browser
restart could retain cookies and stored site state. The original fix forced
Incognito and allocated a new private profile on every launch. The website's
exact storage mechanism was not established; the user confirmed the corrected
session reset worked on the kiosk.

The current build retains forced Incognito and disposable profiles. It changes
the supervisor so browser restarts also work with the new native controls and
independent display-idle timing.

## Reset behavior

- `cage-tty1.service` owns `/run/kiosk-session` with mode `0700`. The historical
  service name now runs restricted Sway and the trusted session supervisor.
- Each browser launch gets a private `browser.*` directory and a nested `session.*`
  directory containing Chromium's profile, cache and XDG config/data.
- Closing the final browser window ends that customer session. The supervisor
  terminates remaining members of its process group, removes its private data,
  waits two seconds and launches Chromium with a different directory.
- Finish session first asks for confirmation. Confirming it, or allowing an idle
  warning countdown to expire, requests the same process-group cleanup and fresh
  launch. Unresponsive browser processes receive a bounded termination fallback.
- Sway and the native supervisor remain running, so an automatic browser reset
  does not restart the independent display-idle clock.
- A supervisor failure exits Sway. Systemd restarts the service, stops its remaining
  processes and removes the private runtime directory.

`HOME` and the Wayland runtime remain available to the browser. The USB shortcut
at `/home/kiosk/USB` continues to work, and a connected USB drive stays mounted.
Resets do not delete the original USB files. Old home-directory browser profiles
are no longer used; this change does not erase unrelated existing data.

Closing one tab while another remains open does not reset the whole session.
The Home button navigates to the configured homepage within the current session.
A browser reset cannot remove projects, uploads or orders stored in a website
account; those may return after login or when reopening a saved project URL.

## Keyboard and interface

```ini
locale=ru_RU.UTF-8
primary_keyboard_layout=ru
secondary_keyboard_layout=us
keyboard_switch=win_space
end_session_button=yes
```

The XKB name `us` provides English. Russian is the default primary layout and
Win + Space is the default switch shortcut. The layouts and shortcut are now
actually configurable. Each fresh browser launch selects the primary layout.
The locale independently controls Chromium/native prompts and Finish/Continue
labels; it does not translate website content.

## Idle reset and screen sleep

```ini
session_idle=15
session_warning=60
dpms_idle=20
```

This warns after 15 minutes without keyboard, mouse or touch input and resets
after another 60 seconds. Continue or actual input cancels the warning. Screen
sleep has its own 20-minute timer. An idle warning can wake a sleeping screen
during configured display hours.

The inactivity timer does not know whether a website is uploading photos or
processing an order. Choose the timeout accordingly; `session_idle=0` disables
it while keeping the explicit Finish button. Display opening hours and a daily
reboot are optional. See [configuration.md](configuration.md) for all settings.

Installer mode suppresses customer reset/display controls, and scheduled reboot
is guarded against interrupting installation.

## Build and deployment

Push `feat/kiosk-config-controls` to the fork to run the Build ISO workflow. It
runs the Python suite and builds the ISO. Download and unpack its `kiosk-os-iso`
artifact. A development system with Nix can also run:

```sh
python3 -m unittest discover -s tests -v
nix build .#iso
```

Boot the new image on test USB media with your working configuration and
`auto_install=no`. If `kiosk_config` is set, the successful remote file supplies
browser/session/display settings; include new values in that file as appropriate.
Network and maintenance authorization remain local.

Editing a config file alone does not update an old runtime. Booting an updated
USB also does not upgrade the internal drive. The existing built-in installer
erases its selected target, so retain configuration and required data before
using that route. This update adds no in-place operating-system updater.

## Acceptance checks on the target kiosk

1. Open astrafoto.ru and select a harmless, recognizable test photo from USB.
   Verify the selection appears without submitting a real order.
2. Close the final browser window. After the homepage reopens, verify that the
   old anonymous selection/cart is absent and another USB upload works.
3. Repeat with Finish session. Check that Continue preserves the current work,
   while confirming Finish clears it. USB originals must remain unchanged.
4. In a text field, physical Q should initially produce `й` with primary `ru`.
   Win + Space should switch it to `q`. Check the file chooser too. End the
   session while English is selected and confirm the next starts in Russian.
5. Temporarily use `session_idle=1`, `session_warning=10` and `dpms_idle=2`.
   Check the warning, Continue and fresh reset. Leave the kiosk untouched after
   reset and confirm the display can still sleep at the independent idle limit.
   Restore the intended production timeouts afterward.
6. Check the Finish button, confirmation, warning and file-picker focus on the
   actual monitor, plus any enabled display hours, cursor hiding and daily reboot.
   Verify the configured Home button and disabled translation prompt still work.

## Automated coverage and limits

`tests/test_browser_session.py` executes the real launcher body with substitute
browser/wallpaper/download programs. It checks clean profiles, cleanup, exit
codes, forced browser termination, unchanged USB/runtime access, locales and
mute flags. `tests/test_session_controls.py` additionally checks real subprocess
group cleanup, a hung child, idle state transitions, schedules, generated Sway
configuration and installer guards.

Nix evaluation and component builds verify the generated packages, policies,
locales and units for both live and installed systems. Native GTK dependencies
can be imported from the packaged runtime. These checks do not prove graphical
focus, actual monitor power behavior or live website uploads; the acceptance
checks above remain necessary for this compositor change.
