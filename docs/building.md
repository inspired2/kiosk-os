# Building from Source

## Prerequisites

- [Nix](https://nixos.org/download.html) with flakes enabled
- A Linux host (native or via Docker)

### Enable Flakes

Add to `~/.config/nix/nix.conf`:

```
experimental-features = nix-command flakes
```

## Building the ISO

### On a Linux host

```bash
git clone https://github.com/inspired2/kiosk-os.git
cd kiosk-os
git switch --detach v1.0.0
nix build .#iso
```

The ISO will be at `result/iso/kiosk-os.iso`.

For ongoing development use `git switch main` instead of the release tag.
The release workflow copies the ISO to `kiosk-os-v1.0.0-x86_64.iso` and publishes
it with `SHA256SUMS`; the internal Nix output keeps its existing filename.
See [Releasing](releasing.md) for version metadata and the publication process.

This USB variant appends a 64 MiB FAT32 `KIOSK_CFG` partition containing
`configs/usb.conf` as `kiosk.conf`. The existing BIOS and UEFI boot entries are
preserved. Flash the whole image to the whole USB device, not to one partition.
No additional partition-creation step is needed after `dd`.

### On macOS (via Docker)

Since NixOS images target x86_64-linux, macOS users need Docker:

```bash
docker run --rm --platform linux/amd64 \
  --security-opt seccomp=unconfined \
  -v "$(pwd):/build" -w /build \
  nixos/nix:latest bash -c "
    echo 'experimental-features = nix-command flakes' >> /etc/nix/nix.conf
    echo 'sandbox = false' >> /etc/nix/nix.conf
    nix build .#iso --accept-flake-config
  "
```

## Flashing to USB

```bash
sudo dd if=result/iso/kiosk-os.iso of=/dev/sdX bs=4M status=progress
sync
```

## Development

### Testing in a VM

For quick iteration, build and run a QEMU VM:

```bash
# On Linux
nix build .#iso
qemu-system-x86_64 -cdrom result/iso/kiosk-os.iso -m 2G -enable-kvm

# Without KVM (slower)
qemu-system-x86_64 -cdrom result/iso/kiosk-os.iso -m 2G
```

To test the configuration partition, attach the image as a USB disk rather
than an optical disc. Use snapshot mode to leave the built image unchanged:

```bash
qemu-system-x86_64 -m 2G -snapshot \
  -device qemu-xhci \
  -drive if=none,id=kioskusb,format=raw,file=result/iso/kiosk-os.iso \
  -device usb-storage,drive=kioskusb,bootindex=1
```

### Nix REPL

Explore the configuration interactively:

```bash
nix repl .#nixosConfigurations.kiosk
```

### Updating nixpkgs

```bash
nix flake update
```

This updates `flake.lock` to the latest nixpkgs revision.
