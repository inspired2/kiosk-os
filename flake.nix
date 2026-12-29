{
  description = "kiosk-os — Open-source kiosk operating system based on NixOS";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.11";
  };

  outputs = { self, nixpkgs }: let
    targetSystem = "x86_64-linux";

    buildIdentity = variant: builtins.toJSON {
      projectRevision = self.rev or (self.dirtyRev or "unknown");
      nixpkgsRevision = nixpkgs.rev or "unknown";
      imageVariant = variant;
    };

    imageIdentity = { ... }: {
      environment.etc."kiosk/build-identity".text = buildIdentity "standard";
    };

    # Shared kiosk modules (used by both ISO and disk)
    kioskModules = [
      ./modules/default.nix
      imageIdentity
      ({ lib, ... }: { system.stateVersion = "24.11"; })
    ];

    # Live ISO configuration
    kioskIso = nixpkgs.lib.nixosSystem {
      system = targetSystem;
      modules = kioskModules ++ [
        "${nixpkgs}/nixos/modules/installer/cd-dvd/iso-image.nix"
        ({ config, lib, pkgs, ... }: {
          # The raw ISO builder derives its name from image.baseName. Keep
          # that path stable for the KIOSK_CFG appender and release workflow.
          image.baseName = lib.mkForce "kiosk-os";
          image.fileName = "kiosk-os.iso";
          isoImage = {
            volumeID = "KIOSK_OS";
            makeEfiBootable = true;
            makeUsbBootable = true;
          };

          # Store the path to the disk system closure for the installer
          # Instead of shipping the flake, we pre-build the disk system
          # and pass its store path to the installer
          environment.etc."kiosk/disk-system".text =
            builtins.toString kioskDisk.config.system.build.toplevel;

          # Include nixos-install tools
          environment.systemPackages = with pkgs; [
            nixos-install-tools
          ];
        })
      ];
    };

    # Disk installation configuration
    # hardware-configuration.nix is generated at install time by nixos-generate-config
    kioskDisk = nixpkgs.lib.nixosSystem {
      system = targetSystem;
      modules = [
        "${nixpkgs}/nixos/modules/profiles/all-hardware.nix"
        ./modules/default.nix
        imageIdentity
        ({ lib, ... }: { system.stateVersion = "24.11"; })
        ({ config, lib, pkgs, modulesPath, ... }: {
          # Bootloader for disk — use GRUB for maximum compatibility
          boot.loader.grub = {
            enable = true;
            efiSupport = true;
            efiInstallAsRemovable = true;
            device = "nodev";
          };

          # Common hardware support (covers most x86 machines)
          boot.initrd.availableKernelModules = [
            "xhci_pci" "ahci" "nvme" "usbhid" "usb_storage" "sd_mod"
            "sr_mod" "virtio_pci" "virtio_blk" "ehci_pci" "uhci_hcd"
          ];

          # Filesystem mounts by label (set during partitioning)
          fileSystems."/" = { device = "/dev/disk/by-label/KIOSK_ROOT"; fsType = "ext4"; };
          fileSystems."/boot" = { device = "/dev/disk/by-label/KIOSK_EFI"; fsType = "vfat"; };
        })
      ];
    };

    # Keep the original BIOS/UEFI hybrid ISO and append an editable FAT volume.
    # makeUsbBootable alone does not create the KIOSK_CFG configuration partition.
    kioskUsbIso = kioskIso.pkgs.callPackage ./lib/make-usb-iso.nix {
      iso = kioskIso.config.system.build.isoImage;
      configFile = ./configs/usb.conf;
    };

    # A separately selected image makes failures before the stage-2 collector
    # visible. Derive parameters from the standard image to avoid recursive
    # definitions and retain its root/filesystem and security parameters.
    kioskDiagnosticIso = kioskIso.extendModules {
      modules = [ ({ lib, ... }: {
        boot.plymouth.enable = lib.mkForce false;
        boot.consoleLogLevel = lib.mkForce 7;
        # modules/boot.nix uses mkForce 0 (priority 50) for the standard image.
        boot.loader.timeout = lib.mkOverride 40 5;
        boot.kernelParams = lib.mkForce ((lib.filter (parameter:
          !(builtins.elem parameter [
            "quiet" "splash" "loglevel=0" "rd.systemd.show_status=false"
            "rd.udev.log_level=3" "udev.log_priority=3" "vt.global_cursor_default=0"
          ])
        ) kioskIso.config.boot.kernelParams) ++ [
          "loglevel=7"
          "systemd.show_status=true"
          "rd.systemd.show_status=true"
          "vt.global_cursor_default=1"
        ]);
        environment.etc."kiosk/build-identity".text =
          lib.mkForce (buildIdentity "diagnostic");
        # Only the collector's bounded, sanitized progress is mirrored here.
        systemd.services.kiosk-boot-diagnostics.serviceConfig = {
          StandardOutput = "journal+console";
          StandardError = "journal+console";
        };
      }) ];
    };

    diagnosticUsbConfig = kioskIso.pkgs.writeText "kiosk-diagnostic.conf"
      (builtins.readFile ./configs/usb.conf + "\n# Offline boot report\nboot_diagnostics=yes\n");

    kioskDiagnosticUsbIso = kioskIso.pkgs.callPackage ./lib/make-usb-iso.nix {
      iso = kioskDiagnosticIso.config.system.build.isoImage;
      configFile = diagnosticUsbConfig;
    };

    usbPicker = kioskIso.pkgs.callPackage ./lib/kiosk-usb-picker.nix {};

    forAllSystems = nixpkgs.lib.genAttrs [
      "x86_64-linux"
      "aarch64-linux"
      "aarch64-darwin"
      "x86_64-darwin"
    ];
  in {
    nixosConfigurations = {
      kiosk = kioskIso;
      kiosk-disk = kioskDisk;
      kiosk-diagnostic = kioskDiagnosticIso;
    };

    packages = forAllSystems (buildSystem: {
      iso = kioskUsbIso;
      iso-diagnostics = kioskDiagnosticUsbIso;
      default = kioskUsbIso;
    });

    checks.x86_64-linux = {
      python-regressions = kioskIso.pkgs.runCommand "kiosk-python-regressions" {
        nativeBuildInputs = [
          (kioskIso.pkgs.python3.withPackages (packages: [ packages.pillow ]))
          kioskIso.pkgs.openssh
          kioskIso.pkgs.curl
        ];
      } ''
        # Exercise the scripts with the interpreter and decoder shipped in
        # the image, rather than the CI runner's unrelated Python version.
        export PYTHONDONTWRITEBYTECODE=1
        python3 -m unittest discover -s ${self}/tests -v
        touch "$out"
      '';
      usb-automount = import ./lib/kiosk-usb-automount-check.nix {
        pkgs = kioskIso.pkgs;
        configurations = {
          live = kioskIso.config;
          disk = kioskDisk.config;
        };
      };
      admin-ssh = import ./lib/kiosk-admin-ssh-check.nix {
        pkgs = kioskIso.pkgs;
        configurations = {
          live = kioskIso.config;
          disk = kioskDisk.config;
          diagnostic = kioskDiagnosticIso.config;
        };
      };
      admin-sudo-vm = import ./lib/kiosk-admin-sudo-check.nix {
        pkgs = kioskIso.pkgs;
      };
      hardware-firmware = import ./lib/kiosk-firmware-check.nix {
        pkgs = kioskIso.pkgs;
        configurations = {
          live = kioskIso.config;
          disk = kioskDisk.config;
          diagnostic = kioskDiagnosticIso.config;
        };
      };
      boot-diagnostics-vm = import ./lib/kiosk-boot-diagnostics-check.nix {
        pkgs = kioskIso.pkgs;
        kioskConfig = kioskIso.config;
      };
      config-cache-vm = import ./lib/kiosk-config-cache-check.nix {
        pkgs = kioskIso.pkgs;
      };
      usb-picker-gtk-guard = usbPicker.guard.tests;
      usb-picker-gtk-lifecycle = usbPicker.guard.lifecycleTests;
      usb-picker-session-startup = usbPicker.startupTests;
      usb-picker-previews = usbPicker.imagePreview.tests;
      usb-picker-backend = kioskIso.pkgs.runCommand "kiosk-usb-picker-backend-check" {} ''
        export LOCALE_ARCHIVE=${kioskIso.pkgs.glibcLocales}/lib/locale/locale-archive
        for kiosk_test_locale in en_US.UTF-8 ru_RU.UTF-8; do
          LC_ALL="$kiosk_test_locale" ${usbPicker.backend}/bin/kiosk-usb-picker-portal --check
        done
        touch "$out"
      '';
    };
  };
}
