{ runCommand, xorriso, dosfstools, mtools, python3, iso, configFile }:

let
  # A stable GUID for this ISO/config pair; no build-time random values.
  diskGuid = builtins.substring 0 32
    (builtins.hashString "sha256" "${iso}:${configFile}");
in
runCommand "kiosk-os-usb.iso" {
  nativeBuildInputs = [ xorriso dosfstools mtools python3 ];
} ''
  mkdir -p "$out/iso" "$out/nix-support"
  export TZ=UTC
  export SOURCE_DATE_EPOCH=315532800

  # FAT32 needs enough clusters: 64 MiB leaves ample room for configuration.
  truncate -s 64M kiosk-cfg.img
  mkfs.vfat --invariant -F 32 -n KIOSK_CFG kiosk-cfg.img
  cp ${configFile} kiosk.conf
  chmod u+w kiosk.conf
  touch -t 198001010000 kiosk.conf
  mcopy -m -i kiosk-cfg.img kiosk.conf ::/kiosk.conf

  # Replay the existing ISOLINUX MBR and BIOS/UEFI El Torito entries before
  # appending partition 3. xorriso also adds it to the existing hybrid GPT.
  # This operates on image files only; nothing partitions the user's USB at boot.
  xorriso -abort_on FAILURE \
    -indev ${iso}/iso/kiosk-os.iso \
    -outdev "$out/iso/kiosk-os.iso" \
    -boot_image any replay \
    -boot_image any gpt_disk_guid=${diskGuid} \
    -joliet on -compliance iso_9660_level=3 \
    -volume_date all_file_dates =315532800 \
    -append_partition 3 0x0c kiosk-cfg.img \
    -commit -end

  # Fail the build if the advertised partition or boot entries are missing.
  # Read byte offsets directly, so validation needs neither root nor loop devices.
  python3 - ${iso}/iso/kiosk-os.iso "$out/iso/kiosk-os.iso" > offsets <<'PY'
  import struct
  import sys

  def header(path):
      with open(path, "rb") as image:
          mbr = image.read(512)
          assert mbr[510:512] == b"\x55\xaa", "Missing MBR signature"
          parts = [struct.unpack_from("<B3sB3sII", mbr, 446 + 16 * i)
                   for i in range(4)]
          image.seek(16 * 2048)
          pvd = image.read(2048)
          assert pvd[:7] == b"\x01CD001\x01", "Missing ISO9660 descriptor"
          assert pvd[40:72].rstrip() == b"KIOSK_OS", "Wrong ISO volume label"
      return mbr, parts

  old_mbr, old = header(sys.argv[1])
  new_mbr, new = header(sys.argv[2])
  assert old[2][4:] == (0, 0), "Input ISO already uses partition 3"
  assert old_mbr[:432] == new_mbr[:432], "MBR boot code changed"
  assert new[0][0] == 0x80, "ISO partition is not bootable"
  assert old[1][2] == new[1][2] == 0xef, "EFI partition missing"
  assert old[1][5] == new[1][5] > 0, "EFI partition size changed"
  assert new[2][2] == 0x0c, "Configuration partition is not FAT32 LBA"
  assert new[2][4] >= new[0][4] + new[0][5], "Config overlaps ISO"
  assert new[2][5] == 64 * 1024 * 1024 // 512, "Wrong config volume size"
  with open(sys.argv[2], "rb") as image:
      image.seek(new[2][4] * 512)
      fat = image.read(512)
      assert fat[71:82] == b"KIOSK_CFG  ", "Wrong FAT volume label"
      assert fat[82:90] == b"FAT32   ", "Wrong FAT type"
  print(new[2][4] * 512, new[1][4] * 512)
  PY
  read -r cfgOffset efiOffset < offsets
  mtype -i "$out/iso/kiosk-os.iso@@$cfgOffset" ::/kiosk.conf > actual.conf
  cmp ${configFile} actual.conf
  mdir -i "$out/iso/kiosk-os.iso@@$efiOffset" ::/EFI/BOOT/BOOTX64.EFI

  xorriso -indev "$out/iso/kiosk-os.iso" \
    -report_system_area plain -report_el_torito plain \
    > "$out/nix-support/image-layout.txt"
  grep -Eq 'El Torito boot img : +[0-9]+ +BIOS +y' "$out/nix-support/image-layout.txt"
  grep -Eq 'El Torito boot img : +[0-9]+ +UEFI +y' "$out/nix-support/image-layout.txt"

  echo "$system" > "$out/nix-support/system"
  echo "file iso $out/iso/kiosk-os.iso" > "$out/nix-support/hydra-build-products"
''
