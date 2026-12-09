# WeChat in a private home. Inside its sandbox ~ is ~/.local/share/wechat, so
# what it writes there (~/.xwechat, the ~/.sys1og.conf device ID, and
# doc/xwechat_files with the chat database; it follows XDG_DOCUMENTS_DIR) stays
# out of the real home, and it can't read the rest of it. ~/dl is shared for sending and saving files; fonts, cursor, GTK theme,
# and the IBus address (Chinese input) are passed in read-only.
{
  config,
  lib,
  pkgs,
  ...
}: let
  home = config.home.homeDirectory;
  wechatHome = "${config.xdg.dataHome}/wechat";
  shared = ["dl"];
  readOnly = [
    ".nix-profile"
    ".local/state/nix/profiles"
    ".local/share/fonts"
    ".local/share/icons"
    ".config/fontconfig"
    ".config/gtk-3.0"
    ".config/gtk-4.0"
    ".config/dconf"
  ];
  # Added after the FHS env binds all of /home, so these mounts win.
  wechat = pkgs.wechat.overrideAttrs (old: {
    extraBwrapArgs =
      (old.extraBwrapArgs or [])
      ++ ["--bind ${wechatHome} ${home}"]
      ++ map (d: "--bind-try ${home}/${d} ${home}/${d}") shared
      ++ map (d: "--ro-bind-try ${home}/${d} ${home}/${d}") readOnly
      # IBus's address file and sockets.
      ++ ["--bind-try ${config.xdg.cacheHome}/ibus ${config.xdg.cacheHome}/ibus"];
  });
in {
  home.packages = [wechat];

  # Move what WeChat already wrote into ~ (once, and not while it runs).
  home.activation.moveWechatHome = lib.hm.dag.entryAfter ["writeBoundary"] ''
    run mkdir -p "${wechatHome}"
    if ! ${pkgs.procps}/bin/pgrep -u "$USER" -x wechat >/dev/null; then
      for p in .xwechat .sys1og.conf doc/xwechat_files; do
        if [[ -e "${home}/$p" && ! -e "${wechatHome}/$p" ]]; then
          run mkdir -p "$(dirname "${wechatHome}/$p")"
          run mv "${home}/$p" "${wechatHome}/$p"
        fi
      done
    elif [[ -e "${home}/.xwechat" ]]; then
      warnEcho "WeChat is running; its files stay in ~ until the next switch"
    fi
  '';
}
