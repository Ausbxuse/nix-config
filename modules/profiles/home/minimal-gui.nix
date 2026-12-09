{
  lib,
  pkgs,
  ...
}: {
  imports = [
    ./minimal.nix
    ../../home/syncthing.nix
    ../../home/display-profile.nix
    ../../home/zathura
    ../../home/firefox
    ../../home/ghostty
    ../../home/dev-tools.nix
    ../../home/android.nix
    ../../home/gnome
    ../../home/autostart
    ../../home/xdg.nix
    ../../home/de
  ];

  home.pointerCursor = {
    enable = true;
    name = "capitaine-cursors-white";
    package = pkgs.capitaine-cursors;
    size = lib.mkDefault 24;
    gtk.enable = true;
    x11.enable = true;
    x11.defaultCursor = "capitaine-cursors-white";
    # Not ~/.icons: libXcursor also searches ~/.local/share/icons (below),
    # and the theme itself is found through XCURSOR_PATH / XDG_DATA_DIRS.
    dotIcons.enable = false;
  };

  # Default cursor theme for X11 apps that don't read XCURSOR_THEME.
  xdg.dataFile."icons/default/index.theme".text = ''
    [Icon Theme]
    Name=Default
    Comment=Default Cursor Theme
    Inherits=capitaine-cursors-white
  '';
}
