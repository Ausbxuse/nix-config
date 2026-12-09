{
  config,
  lib,
  pkgs,
  ...
}: {
  programs = {
    firefox = {
      enable = true;
      # Use the configured graphics wrapper on non-NixOS hosts.
      package = config.lib.nixGL.wrap pkgs.firefox;
      # XDG location (Firefox 147+), so nothing lives in ~/.mozilla.
      configPath = "${config.xdg.configHome}/mozilla/firefox";
      profiles.betterfox = {
        settings = {
          # Prefer a consistent browser identity over per-site workarounds.
          # UA spoofing broke Duolingo's cross-origin Google sign-in button.
          # This also disables other site interventions, but not SmartBlock.
          "extensions.webcompat.enable_interventions" = false;
        };
        extraConfig = builtins.readFile ./user.js;
        # Square corners: Firefox rounds its own frame unless the compositor reports the window
        # tiled, which Forge's tiling doesn't.
        userChrome = ''
          :root { --window-border-radius: 0 !important; }
          #navigator-toolbox, body, dialog::backdrop { border-radius: 0 !important; }
        '';
      };
    };
  };

  # Home Manager keeps ~/.mozilla/native-messaging-hosts (Firefox's fixed path
  # for helper apps) even with no helpers installed, as an empty .keep. None
  # are installed, so skip it; remove this line if one is ever added.
  home.file.".mozilla/native-messaging-hosts".enable = lib.mkForce false;
}
