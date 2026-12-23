{
  config,
  inputs,
  lib,
  pkgs,
  ...
}: let
  # The local build finds Ubuntu's Vulkan drivers and keeps sessions on this host.
  # Keep the desktop and browser fixes across home switches until the pin includes them.
  packages = inputs.valerie.packages.${pkgs.stdenv.hostPlatform.system};
  local = packages.local;
  browser = packages.valerie-browser.overrideAttrs (old: {
    patches = (old.patches or []) ++ [./valerie-browser.patch ./valerie-ime.patch ./valerie-rate.patch ./valerie-keytrap.patch];
    # CEF otherwise masks both GPUs and falls back to software at 4K. At its usual 240 fps a
    # playing video keeps the integrated GPU too busy to answer a key.
    nativeBuildInputs = (old.nativeBuildInputs or []) ++ [pkgs.makeWrapper];
    postFixup = (old.postFixup or "") + ''
      wrapProgram "$out/bin/valerie-browser" \
        --set VALERIE_BROWSER_IGPU_VENDOR amd \
        --set VALERIE_BROWSER_FPS 60 \
        --set __EGL_VENDOR_LIBRARY_FILENAMES ${pkgs.mesa}/share/glvnd/egl_vendor.d/50_mesa.json \
        --set LIBGL_DRIVERS_PATH ${pkgs.mesa}/lib/dri \
        --set GBM_BACKENDS_PATH ${pkgs.mesa}/lib/gbm
    '';
  });
  # Patched before its package is read: the latency patch also changes nix/gpui.patch, which
  # goes into the vendored dependencies.
  pkgsValerie = inputs.valerie.inputs.nixpkgs.legacyPackages.${pkgs.stdenv.hostPlatform.system};
  source = pkgsValerie.applyPatches {
    name = "valerie-source";
    src = inputs.valerie;
    patches = [./valerie-desktop.patch ./valerie-latency.patch ./valerie-server.patch ./valerie-hints.patch ./valerie-corners.patch ./valerie-summary.patch];
  };
  valerie =
    if (inputs.valerie.rev or null) == "41cb67c7f536de6ee219f7b252502d5885e2f45b"
    then
      (pkgsValerie.callPackage "${source}/package.nix" {
        craneLib = inputs.valerie.inputs.crane.mkLib pkgsValerie;
        valerie-browser = browser;
      })
      .local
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
