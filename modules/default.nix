{ config, lib, pkgs, ... }:

let
  kioskVersion = lib.removeSuffix "\n" (builtins.readFile ../VERSION);
in
{
  imports = [
    ./boot.nix
    ./kiosk.nix
    ./display.nix
    ./networking.nix
    ./security.nix
    ./usb.nix
    ./power.nix
    ./config-fetcher.nix
    ./diagnostics.nix
    ./admin.nix
    ./installer.nix
  ];

  # Application release identity shared by the live image and installed system.
  # NixOS system.stateVersion remains the existing compatibility value, 24.11.
  environment.etc."kiosk/version".text = "${kioskVersion}\n";
  system.nixos.label = "kiosk-os-${kioskVersion}";
}
