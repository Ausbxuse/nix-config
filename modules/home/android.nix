# Android tools without ~/.android or ~/Android.
#
# The SDK lives in ~/.local/share/android-sdk (ANDROID_HOME). Settings, AVDs,
# debug.keystore and adb's keys all live in ~/.local/share/android. Each tool
# finds that folder through a different variable: sdkmanager, avdmanager and
# Gradle read ANDROID_USER_HOME, the emulator reads ANDROID_EMULATOR_HOME and
# ANDROID_AVD_HOME (it ignores ANDROID_USER_HOME). adb reads none of them and
# always uses $HOME/.android, so it runs with HOME=~/.local/state/adb, whose
# .android is a symlink back to the settings folder.
{
  config,
  lib,
  pkgs,
  ...
}: let
  sdk = "${config.xdg.dataHome}/android-sdk";
  userHome = "${config.xdg.dataHome}/android";
  adbHome = "${config.xdg.stateHome}/adb";

  adbWrapper = pkgs.writeShellScript "adb" ''
    HOME=${lib.escapeShellArg adbHome} exec ${lib.escapeShellArg "${sdk}/platform-tools/adb.real"} "$@"
  '';
in {
  home.sessionVariables = {
    ANDROID_HOME = sdk;
    ANDROID_USER_HOME = userHome;
    ANDROID_EMULATOR_HOME = userHome;
    ANDROID_AVD_HOME = "${userHome}/avd";
  };
  home.sessionPath = ["${sdk}/platform-tools"];

  home.file."${lib.removePrefix "${config.home.homeDirectory}/" adbHome}/.android".source =
    config.lib.file.mkOutOfStoreSymlink userHome;

  # Gradle, the emulator and Android Studio run the SDK's adb by its full path,
  # so the wrapper replaces the binary there, not just on PATH. An SDK update
  # puts the real binary back; the next switch wraps it again.
  home.activation.wrapSdkAdb = lib.hm.dag.entryAfter ["writeBoundary"] ''
    pt=${lib.escapeShellArg "${sdk}/platform-tools"}
    if [ -f "$pt/adb" ] && [ ! -L "$pt/adb" ]; then
      run mv -f "$pt/adb" "$pt/adb.real"
    fi
    if [ -e "$pt/adb.real" ]; then
      run ln -sfn ${adbWrapper} "$pt/adb"
    fi
  '';
}
