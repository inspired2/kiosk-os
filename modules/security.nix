{ config, lib, pkgs, ... }:

{
  # Disable virtual consoles and Ctrl+Alt+Del
  services.logind.settings.Login = {
    NAutoVTs = 0;
    ReserveVT = 0;
    HandleRebootKey = "ignore";
    HandleRebootKeySec = 0;
  };

  # Chromium enterprise policies for browser lockdown
  environment.etc."chromium/policies/managed/kiosk-policy.json".text = builtins.toJSON {
    DeveloperToolsAvailability = 2;
    TaskManagerEndProcessEnabled = false;
    PrintingEnabled = false;
    DownloadRestrictions = 3;
    PasswordManagerEnabled = false;
    AutofillAddressEnabled = false;
    AutofillCreditCardEnabled = false;
    BookmarkBarEnabled = false;
    EditBookmarksEnabled = false;
    ExtensionInstallBlocklist = [ "*" ];
    # 2 forces Incognito; 1 disables it even when --incognito is requested.
    IncognitoModeAvailability = 2;
    BrowserSignin = 0;
    SyncDisabled = true;
    BackgroundModeEnabled = false;
    TranslateEnabled = false;
    ShowHomeButton = true;
    HomepageIsNewTabPage = false;
    MaximumTabsPerBrowser = 1;
  };

  # Disable core dumps
  systemd.coredump.enable = false;

  # Privileged maintenance is restricted to admin in admin.nix. The kiosk
  # account remains outside wheel and cannot execute the sudo wrappers.
}
