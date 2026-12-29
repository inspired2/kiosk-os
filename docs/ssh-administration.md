# SSH administration

The image includes OpenSSH, but its listener starts only when the effective
configuration explicitly enables SSH and supplies valid administrator public
keys. The account is `admin`, and the supported port is TCP 22.

## Configure one or several administrators

On each administrator's PC, use an existing SSH key or create a dedicated key:

```bash
ssh-keygen -t ed25519 -f ~/.ssh/kiosk_admin -C "kiosk-admin"
cat ~/.ssh/kiosk_admin.pub
```

If that key file already exists, use it or choose a different filename when
generating a new key. The `.pub` file contains the public key for the kiosk.
Keep the matching private key on the administrator's PC.

Put the following in the effective `kiosk.conf`, replacing each placeholder
with the complete key data from the corresponding public-key file:

```ini
admin_ssh=yes
admin_ssh_key=ssh-ed25519 REPLACE_WITH_FIRST_PUBLIC_KEY_DATA first-admin
admin_ssh_key=ssh-ed25519 REPLACE_WITH_SECOND_PUBLIC_KEY_DATA second-admin
```

Use **one complete public key per `admin_ssh_key=` line**. Do not join keys with
commas or `|`. The names at the end of the example are optional comments. Each
key authorizes login to the same `admin` account; these entries do not create
separate Unix accounts.

Up to 32 entries are accepted. Duplicate copies of the same key are installed
once. Every active key entry is validated, so one empty or invalid entry keeps
SSH off instead of silently ignoring a misspelled administrator key. Comment
out unused entries with `#`.

For your existing configuration workflow:

- If `kiosk_config` is absent/commented, put the settings in
  `KIOSK_CFG/kiosk.conf`.
- If `kiosk_config` selects a freshly accepted remote file or its matching
  last-good cache, that file replaces the ordinary local configuration. Put
  `admin_ssh=yes` and **all** `admin_ssh_key` entries in the remote file. Local
  administrator keys are not merged into it.

Reboot the kiosk after saving configuration changes. This also applies when
adding or removing an administrator. The service does not continuously watch
the configuration URL or file. Removing a key prevents future authentication
after the new configuration is applied; it does not retroactively revoke an
already established session. A reboot closes existing sessions.

On installed systems with persistent configuration fallback, a failed remote
request keeps the last accepted remote SSH settings, including the complete
cached key set. Removing a key on the server only takes effect when the kiosk
successfully accepts that updated configuration. If the server is unavailable,
rebooting still uses the cached keys. To select a local administrative
configuration, remove/comment `kiosk_config` in the local `KIOSK_CFG/kiosk.conf`,
provide the intended local SSH settings, and reboot. See
[Last good configuration](configuration.md#last-good-configuration-on-an-installed-kiosk)
for cache lifetime and source-selection rules.

## Connect

Find the kiosk's address in the router/DHCP leases, then run on your PC:

```bash
ssh -o IdentitiesOnly=yes -i ~/.ssh/kiosk_admin admin@KIOSK_IP
```

Replace `KIOSK_IP` with the kiosk's actual IP address. Use the private-key path
with `-i`, not the `.pub` file. The SSH client may ask for that private key's
passphrase. That is different from a password for the kiosk account.

Password login, keyboard-interactive authentication and direct root SSH login
are disabled. Only `admin` can log in by SSH.

## Root maintenance with sudo (v2.1.2 and later)

After connecting as `admin`, open a root login shell with:

```bash
sudo -i
```

No password is required. Check the effective account with `whoami` (it should
print `root`), then use `exit` to return to the `admin` shell. A second `exit`
closes the SSH session. For an individual administrative command, use `sudo`,
for example:

```bash
sudo journalctl -b -u cage-tty1 --no-pager -n 150
```

Every accepted `admin_ssh_key` grants access to the same `admin` account and
therefore full root maintenance privileges. The explicit passwordless rule is
for `admin` running commands as root; membership in `wheel` alone does not
receive passwordless access. The browser's `kiosk` account is outside `wheel`
and cannot execute the privileged `sudo` or `sudoedit` wrappers.

Root and admin passwords remain locked. Use `sudo -i` for maintenance; `su -`
requires a root password, and no default root password is supplied. Direct
root SSH login remains disabled.

This behavior requires an image containing the v2.1.2 change. Earlier images
disable sudo globally; adding a line to `kiosk.conf` cannot enable it. Existing
`admin_ssh=yes` and `admin_ssh_key` settings are sufficient after installing the
updated image. The persistent last-good configuration rules still apply to
SSH keys, including their maintenance privileges, during a server outage.

## Enable, disable and port behavior

The following disables the SSH listener after a reboot:

```ini
admin_ssh=no
```

The default is also disabled. Missing configuration, no keys, an invalid key or
an invalid SSH setting prevents the daemon from starting. Reasons appear in
the `sshd` journal without exposing key material or other configuration values.

The only supported port is 22. Omit `admin_ssh_port` or use
`admin_ssh_port=22`. Other values fail startup explicitly; custom port support
has not been implemented. The NixOS firewall statically permits TCP 22, while
the runtime condition controls whether any SSH daemon listens there.

## Why older versions did not work

The earlier `modules/admin.nix` disabled OpenSSH at build time and expected
the configuration loader to enable it later. The loader never read
`admin_ssh` or installed `admin_ssh_key`, so the daemon, key setup and firewall
exception were missing even when the file said `admin_ssh=yes`.

The repaired module includes the standard NixOS OpenSSH service in both the
live and installed images. The service requires `kiosk-config-fetcher` to
finish, then runs `scripts/kiosk-admin-ssh.py` as an `ExecCondition` before
starting the listener. That script validates the effective settings and
public keys and atomically writes a fresh authorized-key file.

The runtime directory and key file are root-owned, with modes `0755` and
`0644`, respectively. The public file must be readable by `admin`, because
OpenSSH checks authorized keys using that account's effective credentials.
Home-directory authorized-key files are not used; the effective configuration
is the authority for access.

The admin password remains locked. Standard NixOS PAM account/session handling
is retained for public-key authentication. No empty password is created.

You must build and boot/install an image containing this repair. A config-file
change cannot add the missing service to an older image.

## Host identity

NixOS 26.11 generates missing SSH host keys in a separate
`sshd-keygen.service` before the listener starts. This boot-time service can
run even when `admin_ssh=no`. Host keys identify the kiosk; creating them does
not open the SSH listener or authorize a login. The listener still requires
the effective configuration and valid administrator public keys.

Installed systems keep host keys under `/etc/ssh` across normal reboots. The
live ISO's temporary root filesystem does not persist them across reboots,
so a live kiosk can present a different host fingerprint next time it starts.

If your SSH client reports that the host key has changed, verify that you are
connecting to the intended kiosk and that it was rebooted as a live system or
reinstalled. Do not disable SSH host-key checking globally. Private host keys
are not stored on the shared FAT `KIOSK_CFG` partition.

## Troubleshooting

| Client error | What to check |
|---|---|
| `Connection refused` | Correct IP; new image installed; SSH enabled; all public keys valid; effective local/remote file |
| `Connection timed out` | Kiosk powered on and reachable; correct IP; same LAN/routing; network/firewall filtering |
| `Permission denied (publickey)` | Username `admin`; matching private key selected with `-i`; its public key present in the effective config |
| Host key changed | Verify device identity and whether live boot or reinstall regenerated host keys |

For client diagnostics:

```bash
ssh -vv -o IdentitiesOnly=yes -i ~/.ssh/kiosk_admin admin@KIOSK_IP
```

From an authorized maintenance console on the kiosk, inspect:

```bash
systemctl status sshd sshd-keygen --no-pager
journalctl -b -u kiosk-config-fetcher -u sshd-keygen -u sshd --no-pager
ss -ltn 'sport = :22'
```

Do not post private keys or a complete configuration containing Wi-Fi
credentials. The client error and the SSH service's validation message are
usually enough to identify a setup problem.

## Verification

The native `admin-ssh` Nix check runs public-key parsing and multiple-key tests
with the packaged `ssh-keygen`. It also checks the actual generated live,
installed and diagnostic `sshd` configurations using `sshd -G -T`, together
with the generated
systemd service and firewall configuration. The check verifies that the
separate host-key service runs before `sshd` and that the daemon uses the
configured host-key paths while retaining the administrator-key startup gate.
It validates the generated sudoers policy and privileged wrapper permissions.
The separate `admin-sudo-vm` check exercises an actual administrator SSH login,
passwordless root commands, and denial to the kiosk account.

```bash
python3 -m unittest discover -s tests
nix build --no-link .#checks.x86_64-linux.admin-ssh
nix build --no-link -L .#checks.x86_64-linux.admin-sudo-vm
```

On a rebuilt kiosk, check that each configured private key can log in, an
unconfigured key is refused, and setting `admin_ssh=no` stops the listener after
reboot. Remove one of two configured keys and reboot: only the remaining key
should authenticate. Verify `sudo -n id -u` prints `0` and `sudo -i` opens a root
shell without a password prompt. Browser reset and USB-only upload behavior
should remain available during an administrator session.
