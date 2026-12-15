# Fresh browser session after the last window closes

This fix builds on the working USB/restart/configuration version at commit
`5d548afcdb325a6b3080f91e80c4c17289c6fa8b`. It applies to both the live USB and
installed-system configurations.

## Cause

The launcher requested `--incognito`, but the managed Chromium policy set
`IncognitoModeAvailability = 1`, which disables Incognito. The launcher also
reused Chromium's default profile in `/home/kiosk/.config/chromium`. Restarting
the process could therefore reopen a website with the previous customer's
cookies and stored site state.

The observed symptom was selected photos still appearing on astrafoto.ru after
the homepage restarted. The browser configuration defect is confirmed; the
website's exact storage mechanism has not been established.

## Reset behavior

- The `cage-tty1` service owns a private `/run/kiosk-session` directory with mode
  `0700`. Its lifetime is tied to the service, including automatic restarts.
- Every launcher invocation allocates a unique `session.*` directory there.
  Chromium's user data, disk cache and XDG config/cache/data directories all
  point inside it. The launcher refuses to start if this allocation fails.
- Managed policy now forces Incognito (`IncognitoModeAvailability = 2`), and the
  launcher retains `--incognito` and the selected fullscreen/kiosk mode.
- On ordinary browser exit or a browser error, the launcher removes its own
  session directory and stops its wallpaper child. It preserves Chromium's
  exit status. Systemd stops remaining processes in the service control group
  and removes the runtime directory when the service stops. A subsequent launch
  allocates a different directory.
- `Restart=always` retains the homepage restart after the last browser window
  closes. The restart delay remains two seconds plus browser startup time.

`HOME`, the Wayland runtime directory and the USB mount service are unchanged.
The file chooser can continue to reach `/home/kiosk/USB`. The fix does not delete
old home-directory profiles or the original files on USB drives; new browser
sessions no longer use the old profiles. A USB drive left connected remains
accessible through the upload picker.

The reset applies when the browser session ends. Closing one of several tabs or
windows while another remains open does not end that session. The separate idle
watcher is outside this change.

## Russian and English keyboard layouts

The same build enables two layouts at the Cage service level:

```ini
XKB_DEFAULT_LAYOUT=ru,us
XKB_DEFAULT_OPTIONS=grp:win_space_toggle
```

The XKB name `us` supplies the English layout. Russian is first/default, and
**Win + Space** switches between the layouts. Setting these variables on the
service makes them available before Cage initializes its keyboard, including
input sent to Chromium and its file picker. Setting them only in the browser
launcher would be too late for Cage.

No additional `kiosk.conf` setting is required. The existing
`primary_keyboard_layout` and `secondary_keyboard_layout` config keys remain
unimplemented; this build selects `ru,us` directly. Each new Cage session starts
in Russian.

## Build and deployment

Push `fix/stateless-browser-session` to the fork to run the Build ISO workflow.
It runs the Python regression suite and builds the ISO. Download `kiosk-os-iso`
from that run's artifacts and unpack it. An administrator with Nix can also run:

```sh
python3 -m unittest discover -s tests -v
nix build .#iso
```

Boot the new image on a spare USB with your working configuration and
`auto_install=no` for the acceptance test below. Keep the existing remote
configuration behavior in mind: a successfully fetched remote file supplies the
effective homepage and browser settings.

This changes the installed launcher, systemd unit and Chromium policy. Editing
`kiosk.conf` alone does not update an old system. If the kiosk runs from an
internal drive, testing a new USB image does not update that drive either. It
must run a system built from this change. The existing built-in installer erases
the selected target drive, so save its configuration and any needed data before
using that installation route. This patch does not add an in-place updater.

## Acceptance test on astrafoto.ru

1. Boot the updated kiosk and open the usual photo-order screen on astrafoto.ru.
   Select a harmless, recognizable test photo from USB. Verify its thumbnail or
   selection appears. Do not submit a real order for this test.
2. Close the last browser tab/window. Wait for the homepage to reopen.
3. Return to the same photo-order screen. Verify that the previous photo
   selection, thumbnails and anonymous draft/cart are absent.
4. Select another test photo through the USB picker and confirm selection and
   upload still work. Repeat the close-and-reopen check.
5. In a text field, press the physical Q key: it should produce `й` initially.
   Press Win + Space and press Q again: it should produce `q`. Switch back and
   verify `й`. Check the shortcut in the USB file picker's text/search field too.
6. Leave English selected, close the final browser window and wait for the fresh
   homepage. Verify the new session starts in Russian again.

If the previous photos still appear, record whether they return before any
login, only after logging into an account, or only when opening a saved project
URL. A fresh browser profile cannot delete photos already stored on the server,
orders or account-owned projects. Restoring those through an account or a shared
project URL needs separate website behavior.

## Automated coverage and limits

`tests/test_browser_session.py` executes the actual launcher body with substitute
browser, wallpaper and download programs. It checks consecutive clean profiles,
profile cleanup, retained exit codes, wallpaper cleanup, a killed browser,
failure without a runtime directory, and continued access to the unchanged USB
link and Wayland runtime path. Existing USB tests remain in the suite.

These are lifecycle tests, not a real Chromium, USB hardware or astrafoto upload
test. Nix evaluation/build additionally verifies the generated launcher, policy
and unit for both live and installed systems. Hardware acceptance remains
necessary before treating the website symptom as resolved.

## Implementation references

- [Chromium Incognito policy values](https://chromium.googlesource.com/chromium/src/+/main/components/policy/resources/templates/policy_definitions/Miscellaneous/IncognitoModeAvailability.yaml)
- [Chromium user data directory](https://chromium.googlesource.com/chromium/src/+/main/docs/user_data_dir.md)
- [systemd runtime directory lifecycle](https://www.freedesktop.org/software/systemd/man/256/systemd.exec.html)
- [Cage keyboard environment variables](https://github.com/cage-kiosk/cage/wiki/Configuration)
