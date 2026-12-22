{ pkgs, configurations }:

let
  inherit (pkgs) lib;
  requiredFirmware = [
    "amdgpu/picasso_gpu_info.bin"
    "amdgpu/picasso_ip_discovery.bin"
    "rtl_nic/rtl8168h-2.fw"
  ];
  checkConfiguration = variant: config:
    let
      firmwareRoot = "${config.hardware.firmware}/lib/firmware";
      modprobeRule = config.environment.etc."modprobe.d/firmware.conf".text or "";
    in ''
      if [ ${lib.escapeShellArg modprobeRule} != ${lib.escapeShellArg "options firmware_class path=${firmwareRoot}"} ]; then
        printf '%s: firmware_class does not reference the configured firmware tree\n' ${lib.escapeShellArg variant} >&2
        exit 1
      fi
      for firmware_name in ${lib.concatMapStringsSep " " lib.escapeShellArg requiredFirmware}; do
        check_firmware ${lib.escapeShellArg variant} ${lib.escapeShellArg firmwareRoot} "$firmware_name"
      done
    '';
in
pkgs.runCommand "kiosk-hardware-firmware-check" {} ''
  # Test the merged tree that NixOS exposes to the kernel, not just the
  # linux-firmware package, which can exist in an unrelated disk closure.
  mkdir -p "$out"
  printf 'Effective runtime firmware checks:\n' > "$out/result.txt"

  check_firmware() {
    local variant="$1" firmware_root="$2" firmware_name="$3"
    local suffix candidate checked decoder
    for suffix in "" .xz .zst; do
      candidate="$firmware_root/$firmware_name$suffix"
      [ -e "$candidate" ] || continue
      if [ ! -f "$candidate" ] || [ ! -r "$candidate" ] || [ ! -s "$candidate" ]; then
        printf '%s: unreadable or empty firmware: %s\n' "$variant" "$candidate" >&2
        return 1
      fi
      checked="$candidate"
      case "$suffix" in
        .xz) decoder=${lib.escapeShellArg "${pkgs.xz}/bin/xz"} ;;
        .zst) decoder=${lib.escapeShellArg "${pkgs.zstd}/bin/zstd"} ;;
      esac
      if [ -n "$suffix" ]; then
        checked="$TMPDIR/kiosk-firmware-decoded"
        # A complete decode validates compressed data and also rejects a
        # valid compressed frame containing zero bytes of actual firmware.
        if ! "$decoder" -dc -- "$candidate" > "$checked"; then
          printf '%s: invalid compressed firmware: %s\n' "$variant" "$candidate" >&2
          return 1
        fi
        if [ ! -s "$checked" ]; then
          printf '%s: decoded firmware is empty: %s\n' "$variant" "$candidate" >&2
          return 1
        fi
      fi
      printf '%s: %s\n' "$variant" "$candidate" >> "$out/result.txt"
      return 0
    done
    printf '%s: missing %s (raw, .xz or .zst) in %s\n' "$variant" "$firmware_name" "$firmware_root" >&2
    return 1
  }

  ${lib.concatStringsSep "\n" (lib.mapAttrsToList checkConfiguration configurations)}
''
