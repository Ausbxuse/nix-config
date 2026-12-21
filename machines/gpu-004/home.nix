{
  config,
  inputs,
  lib,
  pkgs,
  ...
}: let
  # The local build finds Ubuntu's Vulkan drivers and keeps sessions on this host.
  # Keep the local startup and queue fixes across just home until the pin includes them.
  local = inputs.valerie.packages.${pkgs.stdenv.hostPlatform.system}.local;
  valerie =
    if (inputs.valerie.rev or null) == "41cb67c7f536de6ee219f7b252502d5885e2f45b"
    then
      local.overrideAttrs (old: {
        patches = (old.patches or []) ++ [./valerie-desktop.patch];
      })
    else local;
in {
  # 27" 4K at ~70 cm: size 10 gives a 2.3 mm x-height (~0.19°), 225 columns.
  programs.ghostty.settings.font-size = lib.mkForce 10;

  # Keep the locally installed Qbing companion enabled across home switches.
  dconf.settings."org/gnome/shell".enabled-extensions = lib.mkAfter ["cstimer-companion@local"];
  # The companion's top-bar stylesheet sets Inter and Geist Mono.
  home.packages = [
    pkgs.inter
    pkgs.geist-font
    valerie
  ];

  # GNOME keeps watching the old profile directory after a Nix profile switch.
  xdg.dataFile."applications/valerie.desktop".source = "${valerie}/share/applications/valerie.desktop";

  # Valerie already reads and moves tmux windows. Give each agent one window in main.
  systemd.user.services.tmux-agent-windows = {
    Unit = {
      Description = "Keep tmux agent windows aligned with Valerie";
      After = ["tmux.service"];
    };
    Service = {
      Environment = [
        "TMUX_TMPDIR=%t"
        "PATH=${config.programs.tmux.package}/bin:${config.home.profileDirectory}/bin:%h/.local/bin:/usr/bin:/bin"
      ];
      ExecStart = "${pkgs.python3}/bin/python3 ${./agent-windows.py} --watch";
      Restart = "on-failure";
      RestartSec = 5;
    };
    Install.WantedBy = ["default.target"];
  };

  # DP-4 (Dell S2725QC) on the left, HDMI-2 (MSI MP273U) rotated right beside it.
  my.gnome.wallpaperMonitors = [
    {
      x = 0;
      y = 0;
      width = 3840;
      height = 2160;
    }
    {
      x = 3840;
      y = 0;
      width = 2160;
      height = 3840;
    }
  ];
}
