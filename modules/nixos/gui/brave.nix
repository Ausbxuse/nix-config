# Brave keeps its download folder in its own Preferences, so it kept recreating
# ~/Downloads after the XDG folders moved. A managed policy pins it to the
# user's XDG download folder (one source of truth: xdg.userDirs.download in
# Home Manager). Browser policies live in /etc, which Home Manager can't write.
# Managed means Brave shows the setting as set by policy and locks it.
{
  config,
  lib,
  username,
  ...
}: let
  hm = config.home-manager.users.${username} or null;
  dirs = if hm == null then null else hm.xdg.userDirs;
in {
  config = lib.mkIf (dirs != null && dirs.enable && dirs.download != null) {
    environment.etc."brave/policies/managed/download-directory.json".text = builtins.toJSON {
      DownloadDirectory = dirs.download;
    };
  };
}
