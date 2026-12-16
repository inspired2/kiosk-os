{ pkgs, configurations }:

let
  script = ../scripts/kiosk-usb-automount.py;
  facts = builtins.mapAttrs (_: config: {
    execStart = config.systemd.services.kiosk-usb-automount.serviceConfig.ExecStart;
    requires = config.systemd.services.kiosk-usb-automount.requires;
    python = "${pkgs.python3}/bin/python3";
  }) configurations;
  factsFile = pkgs.writeText "kiosk-usb-automount-facts.json" (builtins.toJSON facts);
  smartcols = "${pkgs.lib.getLib pkgs.util-linux}/lib/libsmartcols.so.1";
in
pkgs.runCommand "kiosk-usb-automount-encoding-check" {} ''
  # Exercise strict ASCII and UTF-8 Python startup environments. The helper
  # uses the actual util-linux JSON writer, but no real block devices or mounts.
  for kiosk_test_locale in C C.UTF-8; do
    LC_ALL="$kiosk_test_locale" PYTHONUTF8=0 PYTHONCOERCECLOCALE=0 \
      ${pkgs.python3}/bin/python3 ${../tests/check_usb_label_scan.py} \
      ${script} ${smartcols} ${factsFile}
  done
  mkdir -p "$out"
  printf 'Native volume-label encoding checks passed.\n' > "$out/result.txt"
''
