# Releasing kiosk-os

`main` is the release branch. The current release configuration is **1.1.0**,
tagged **`v1.1.0`**. The first numbered release remains available as `v1.0.0`.
Feature development continues on separate branches.

## Version metadata

`VERSION` contains the application version as `MAJOR.MINOR.PATCH`. Both the live
image and installed system expose it at `/etc/kiosk/version` and use
`kiosk-os-<version>` as the boot generation label.

Keep NixOS `system.stateVersion = "24.11"` unchanged when changing this project
version. That setting controls NixOS compatibility behavior.

Each version needs release notes at `docs/releases/v<version>.md`. The workflow
rejects a tag that differs from `v<version>` and requires a nonempty notes file.

## Prepare a release

1. Merge the reviewed feature/fix branch into `main`.
2. Update `VERSION`, the matching release notes, and version-specific download
   examples in the documentation.
3. Run `python3 -m unittest discover -s tests -v` and `nix build .#iso` on a
   Linux build host, or allow the branch workflow to perform the ISO build.
4. Perform the kiosk acceptance checks relevant to the changes. Record any
   remaining limits in the release notes.
5. Commit the release configuration before creating an annotated tag.

For v1.1.0, once `main` contains the reviewed merge and release configuration:

```sh
git switch main
git tag -a v1.1.0 -m "kiosk-os v1.1.0"
git push --atomic origin main refs/tags/v1.1.0
```

Do not recreate the tag if it already exists. When importing a prepared Git
bundle that already contains the annotated tag, skip `git tag` and push the
imported branch and exact tag. No force-push or broad `--tags` push is needed.

## GitHub setup and publication

Set the repository's default branch to `main` after it exists remotely. An
authenticated repository owner can do this in GitHub Settings → General →
Default branch. The release commands above use ordinary Git.

The existing Build ISO workflow runs on pushes to `main` and tags `v*`.
For a version tag it:

1. Checks the tag against `VERSION` and verifies the release notes.
2. Runs the Python regression suite and all five native checks: USB label
   decoding, SSH configuration, the picker backend, GTK fallback protection
   and image previews. It then builds `nix build .#iso`.
3. Copies `result/iso/kiosk-os.iso` to
   `dist/kiosk-os-v<version>-x86_64.iso`.
4. Generates and verifies `dist/SHA256SUMS`.
5. Uploads the ISO/checksum Actions artifact.
6. Creates a non-draft, non-prerelease GitHub Release using the curated notes,
   attaches the ISO and checksum, and marks it as the latest release.

A failed build must not be reported as a published release. The Git tag can
exist before its release assets are ready. Inspect the Actions run for that
tag and retry the failed job after resolving a transient runner/build failure.
If the source needs changes, use a new version/tag rather than moving a
published tag.

For v1.1.0 the intended assets are:

```text
kiosk-os-v1.1.0-x86_64.iso
SHA256SUMS
```

From a directory containing both downloaded files:

```sh
sha256sum --check SHA256SUMS
```
