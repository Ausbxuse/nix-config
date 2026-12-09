{
  config,
  lib,
  pkgs,
  inputs,
  ...
}: let
  defaultLocalModel = "qwen3.6:27b";
  # Valkrie on razy (LESLEY's Gemma and voice, vitals, receive): off for now (22 November).
  # The units stay installed, only not started at login; true brings them back.
  valkrie = false;
in {
  imports = [
    ../../modules/home/gnome-tweaks.nix
    ../../modules/home/codex-local.nix
    ../../modules/home/ollama-agent.nix
    ../../modules/home/wechat.nix
  ];

  my.codexLocal = {
    enable = false;
    localModel = defaultLocalModel;
    models = [defaultLocalModel];
  };

  # Plover: stenography with the laptop's QWERTY keys (keyboard machine); Wayland access in nixos.nix.
  # Plover shows every Qt warning as a dialog; on Wayland Qt's input-method code warns
  # harmlessly about text-input focus ("Trying to disable … but 0x0 is focused").
  home.packages = [
    # valerie: the GPUI workspace app (~/src/public/valerie); brings its .desktop entry and icon.
    inputs.valerie.packages.${pkgs.stdenv.hostPlatform.system}.default
    pkgs.gnomeExtensions.brightness-control-using-ddcutil
    (pkgs.symlinkJoin {
      name = "plover";
      # Patched to skip keyboards a remapper already holds: interception-tools (Caps Lock as
      # Esc/Ctrl, modules/nixos/gui/gnome.nix) grabs every physical keyboard, and grabbing those
      # failed Plover's start ("Device or resource busy"); their virtual copies are taken instead.
      paths = [
        (pkgs.plover.overridePythonAttrs (old: {
          patches = (old.patches or []) ++ [./plover-skip-grabbed-keyboards.patch];
        }))
      ];
      nativeBuildInputs = [pkgs.makeWrapper];
      # Plover shows every Qt warning as a dialog; Qt's Wayland text input warns on each focus
      # change ("Trying to disable … but 0x0 is focused"), so closing the dialog brought another.
      postBuild = ''
        wrapProgram $out/bin/plover --set QT_LOGGING_RULES "qt.qpa.input.methods.warning=false;qt.qpa.wayland.textinput.warning=false"
      '';
    })
  ];
  # A brightness slider for the external monitor in the system menu, beside the laptop's
  # (DDC/CI; hardware.i2c in nixos.nix).
  dconf.settings."org/gnome/shell".enabled-extensions = lib.mkAfter ["display-brightness-ddcutil@themightydeity.github.com"];
  # A slider step took ~650 ms to reach the Philips (ddcutil's default DDC sleeps, a read-back
  # check and its startup probes); 0.3x the sleeps (the extension divides this by 40), no
  # read-back and no probes: ~90 ms, every write landing (measured 29 November). The extra
  # arguments go on writes only.
  dconf.settings."org/gnome/shell/extensions/display-brightness-ddcutil" = {
    ddcutil-sleep-multiplier = 12.0;
    ddcutil-additional-args = "--noverify --skip-ddc-checks";
    # In the system menu's popup (Quick Settings), not as its own top-bar button.
    button-location = 1;
  };
  # The extension looks for DDC monitors once, when GNOME starts, and again only when the
  # layout changes; at login the Philips didn't answer yet (EREMOTEIO), so it had no slider until
  # the extension was reloaded. Once a monitor answers over DDC, reload it, once.
  systemd.user.services.ddcutil-extension-retry = {
    Unit = {
      Description = "Reload the ddcutil brightness extension once external monitors answer";
      After = ["graphical-session.target"];
      PartOf = ["graphical-session.target"];
    };
    Service = {
      # Started, not waited on: a switch waited out its two minutes of tries (5 December, no
      # monitor plugged in: Home Manager timed out and the switch failed).
      Type = "exec";
      ExecStart = pkgs.writeShellScript "ddcutil-extension-retry" ''
        export PATH=${lib.makeBinPath [pkgs.ddcutil pkgs.gnome-shell pkgs.coreutils pkgs.gnugrep pkgs.gawk]}
        uuid=display-brightness-ddcutil@themightydeity.github.com
        # Nothing to wait for without an external monitor (and every try probes each I2C bus).
        grep -qx connected /sys/class/drm/card*-{DP,HDMI-A}-*/status 2>/dev/null || exit 0
        for _ in $(seq 30); do
          for bus in $(ddcutil detect --brief 2>/dev/null | awk '/I2C bus:/{sub("/dev/i2c-","",$3); print $3}'); do
            if ddcutil getvcp --brief D6 --bus "$bus" 2>/dev/null | grep -q ' x01$'; then
              gnome-extensions disable "$uuid" && gnome-extensions enable "$uuid"
              exit 0
            fi
          done
          sleep 4
        done
      '';
    };
    Install.WantedBy = ["graphical-session.target"];
  };

  # LESLEY's model (Valkrie on timy): Gemma 4 26B in Google's own 4-bit (trained for it, QAT),
  # always loaded, served by llama.cpp's server (Ollama until 10 November: as smart on her 56 test
  # messages, 51 each, and 2.6 GB smaller). Only on the tailnet address, timy's one way into razy (the Headscale policy),
  # at Ollama's port, so nothing on timy changed. Two conversations cached at once, her window
  # and a call; her lesley.env on timy compacts at 88k, under the 96k (llama.cpp turns a
  # longer one down where Ollama cut its start).
  services.ollama-agent.enable = false;
  systemd.user.services.gemma = let
    host = "100.64.0.1";
    dir = "${config.home.homeDirectory}/.local/state/gemma";
    llama = pkgs.callPackage ./llama-cpp-gemma.nix {};
    # At boot, wait for Tailscale to give razy its tailnet address (the only one it listens on;
    # before it, the bind fails).
    tailnet = pkgs.writeShellScript "gemma-wait-for-tailnet" ''
      for _ in $(${pkgs.coreutils}/bin/seq 300); do
        ${pkgs.iproute2}/bin/ip -4 -o addr show | ${pkgs.gnugrep}/bin/grep -q " ${host}/" && exit 0
        ${pkgs.coreutils}/bin/sleep 1
      done
      echo "no ${host} after 5 minutes" >&2
      exit 1
    '';
    # The model and its picture reader, fetched once (16 GB), at the revision tried and checked.
    fetch = pkgs.writeShellScript "gemma-fetch" ''
      set -eu
      export PATH=${lib.makeBinPath [pkgs.coreutils pkgs.curl]}
      mkdir -p ${dir}
      get() {
        [ -s "${dir}/$1" ] && return 0
        curl -fL --retry 10 --retry-all-errors -C - -o "${dir}/$1.part" \
          "https://huggingface.co/google/gemma-4-26B-A4B-it-qat-q4_0-gguf/resolve/d1c082be9cf3c8a514acf63b8761f4b41935842e/$1"
        echo "$2  ${dir}/$1.part" | sha256sum -c --quiet
        mv "${dir}/$1.part" "${dir}/$1"
      }
      get gemma-4-26B_q4_0-it.gguf 3eca3b8f6d7baf218a7dd6bba5fb59a56ee25fe2d567b6f5f589b4f697eca51d
      get gemma-4-26B-it-mmproj.gguf a359953a076b877db30c31dbbb4c6d93b4a6e017ee5db5784247e4d4c0dd4f3b
    '';
  in {
    Unit = {
      Description = "Gemma 4 for LESLEY on timy (llama.cpp)";
      After = ["network-online.target"];
      # Only on AC (lesley-on-ac below); so waking or logging in on battery doesn't start it.
      ConditionACPower = true;
    };
    Service = {
      ExecStartPre = ["${tailnet}" "${fetch}"];
      # Thinking off (the user's wish; the relay's "thinking disabled" isn't read by llama.cpp),
      # the conversations' memory in 8 bits as before. Her voice shares the GPU (gpu-004 let go,
      # 10 November: 8.1 GB), so its picture reader runs on the CPU (a picture takes a second or two
      # longer), the conversations get 96k each, and 5 of its 30 layers keep their experts in RAM
      # (each answer about 0.15 s later; measured on razy, 4 layers there wrote 104 tokens a second,
      # none 191). A conversation moved out of the GPU (auto mode's safety checks take a slot) is kept
      # in RAM to come back to: 1.6-3.7 GB each, so 12 GB, not 8, keeps her window's and a call's.
      ExecStart = lib.concatStringsSep " " [
        "${llama}/bin/llama-server"
        "-m ${dir}/gemma-4-26B_q4_0-it.gguf --mmproj ${dir}/gemma-4-26B-it-mmproj.gguf --no-mmproj-offload -a gemma4:26b"
        "--host ${host} --port 11434 --no-webui"
        "--jinja --reasoning off"
        "-c 196608 -np 2 -ngl 99 --n-cpu-moe 5 -fa on -ctk q8_0 -ctv q8_0 --cache-ram 12288"
      ];
      # The first start fetches 16 GB.
      TimeoutStartSec = "2h";
      Restart = "always";
      RestartSec = 10;
    };
    Install.WantedBy = lib.optional valkrie "default.target";
  };

  # LESLEY's Gemma and voice run only on AC. Together they hold about 20 GB of the 30 GB of RAM
  # (Gemma's conversation cache up to 12 GB, the voice 9.5 GB), which on battery, with Firefox,
  # filled zram and swapped the desktop to disk. Unplugged, both stop; plugged in, both start.
  # Only on a change, so either can still be started by hand on battery. Woken by the kernel's
  # power_supply events (no polling); the check itself uses only shell builtins.
  systemd.user.services.lesley-on-ac = {
    Unit.Description = "LESLEY's Gemma and voice only while on AC power";
    Service = {
      ExecStart = pkgs.writeShellScript "lesley-on-ac" ''
        export PATH=${lib.makeBinPath [pkgs.systemd]}
        units="gemma.service valkrie-voice.service"
        on_ac() {
          local type online
          for t in /sys/class/power_supply/*/type; do
            read -r type <"$t"
            [ "$type" = Mains ] || continue
            read -r online <"''${t%/type}/online"
            [ "$online" = 1 ] && return 0
          done
          return 1
        }
        last=
        apply() {
          local now=battery
          on_ac && now=ac
          [ "$now" = "$last" ] && return
          if [ "$now" = ac ]; then
            echo "on AC: starting $units"
            systemctl --user start --no-block $units || true
          else
            echo "on battery: stopping $units"
            systemctl --user stop $units || true
          fi
          last=$now
        }
        # Listen first, then look, so a change in between isn't missed.
        exec 3< <(udevadm monitor --udev --subsystem-match=power_supply)
        apply
        while read -r _ <&3; do apply; done
      '';
      Restart = "always";
      RestartSec = 5;
    };
    Install.WantedBy = lib.optional valkrie "default.target";
  };

  # The voice's unit is valkrie's own (~/.config/systemd/user), so only a drop-in: like Gemma's,
  # a switch or login on battery doesn't start it (20 November: a switch did, 15 GB on battery).
  xdg.configFile."systemd/user/valkrie-voice.service.d/ac-only.conf".text = ''
    [Unit]
    ConditionACPower=true
  '';

  # Server mode on AC (see razy-inhibit-lid-suspend-while-docked): never
  # suspend when idle while plugged in; on battery, as everywhere else.
  dconf.settings."org/gnome/settings-daemon/plugins/power".sleep-inactive-ac-type = lib.mkForce "nothing";

  # No media plays until clicked (5: block audio and video). A news page's autoplaying videos
  # ran for hours into the muted speaker, a third of a core (6 December, on battery).
  programs.firefox.profiles.betterfox.extraConfig = lib.mkAfter ''
    user_pref("browser.uidensity", 1);
    user_pref("media.autoplay.default", 5);
  '';

  # Firefox on the Intel GPU only. It loaded NVIDIA's EGL and GLX too, holding 14 handles on the
  # 5090 for as long as it ran, so the card never slept (8 December, after a restart).
  programs.firefox.package = lib.mkForce (pkgs.firefox.overrideAttrs (old: {
    makeWrapperArgs = old.makeWrapperArgs ++ [
      "--set" "__EGL_VENDOR_LIBRARY_FILENAMES" "/run/opengl-driver/share/glvnd/egl_vendor.d/50_mesa.json"
      "--set" "__GLX_VENDOR_LIBRARY_NAME" "mesa"
      "--set" "VK_DRIVER_FILES" "/run/opengl-driver/share/vulkan/icd.d/intel_icd.x86_64.json"
    ];
  }));

  # While the output is muted, its streams play into a null sink so the audio DSP can sleep. A
  # claude.ai tab's silent Web Audio stream into the muted speaker kept it running: 6.7 W against
  # 5.65 W with the stream moved (8 December, on battery). Unmuting moves them back.
  systemd.user.services.muted-audio-sleeps = {
    Unit = {
      Description = "Streams on a muted output go to a null sink, so the audio hardware sleeps";
      After = ["pipewire-pulse.service"];
    };
    Service = {
      ExecStart = pkgs.writeShellScript "muted-audio-sleeps" ''
        export PATH=${lib.makeBinPath [pkgs.pulseaudio pkgs.gawk pkgs.gnugrep pkgs.coreutils]}
        null=muted_out
        pactl list short sinks | grep -q "	$null	" ||
          pactl load-module module-null-sink sink_name=$null sink_properties=device.description=Muted >/dev/null
        id() { pactl list short sinks | awk -v n="$1" '$2 == n { print $1 }'; }
        move() { for s in $(pactl list short sink-inputs | awk -v f="$1" '$2 == f { print $1 }'); do pactl move-sink-input "$s" "$2"; done; }
        apply() {
          def=$(pactl get-default-sink); [ "$def" = $null ] && return
          if pactl get-sink-mute "$def" | grep -q yes; then move "$(id "$def")" $null; else move "$(id $null)" "$def"; fi
        }
        apply
        stdbuf -oL pactl subscribe | while read -r e; do
          case $e in *"on sink "*|*"on sink-input "*|*"on server"*) ;; *) continue ;; esac
          while read -r -t 0.3 e; do :; done
          apply
        done
      '';
      Restart = "always";
      RestartSec = 5;
    };
    Install.WantedBy = ["default.target"];
  };

  # razy's vital signs in Valkrie's drawer, like the other machines'. timy reads those over SSH,
  # but may not reach razy, so razy sends its own to timy's server every 20 seconds: the lines
  # of READ in valkrie's desktop/src/machines.rs (keep the two alike), nothing else.
  # Not the GPU's while it's asleep or on battery: nvidia-smi wakes it.
  systemd.user.services.valkrie-vitals = {
    Unit.Description = "Valkrie: razy's vital signs, sent to timy's drawer";
    Service = {
      ExecStart = pkgs.writeShellScript "valkrie-vitals" ''
        export PATH=${lib.makeBinPath [pkgs.coreutils pkgs.gawk pkgs.curl]}:/run/current-system/sw/bin
        while :; do
          {
            awk '/^MemTotal:/{t=$2} /^MemAvailable:/{a=$2} END{print "M",t,a}' /proc/meminfo
            df -P -B1 "$HOME" | awk 'NR==2{print "D",$2,$4}'
            awk '{print "L",$1,$2,$3}' /proc/loadavg
            for h in /sys/class/hwmon/hwmon*; do
              n=$(cat "$h/name" 2>/dev/null)
              for t in "$h"/temp*_input; do [ -r "$t" ] && echo "T $n $(cat "$t")"; done
            done
            for b in /sys/class/power_supply/BAT*; do [ -r "$b/capacity" ] && echo "B $(cat "$b/capacity") $(cat "$b/status" 2>/dev/null)"; done
            quiet=
            for g in /sys/bus/pci/drivers/nvidia/*/power/runtime_status; do [ "$(cat "$g" 2>/dev/null)" = suspended ] && quiet=1; done
            for b in /sys/class/power_supply/BAT*; do [ "$(cat "$b/status" 2>/dev/null)" = Discharging ] && quiet=1; done
            [ -z "$quiet" ] && command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi --query-gpu=name,temperature.gpu,utilization.gpu,memory.used,memory.total --format=csv,noheader,nounits | sed 's/^/G /'
          } | curl -s -m 10 -o /dev/null --data-binary @- http://100.64.0.4:7878/machines/report || true
          sleep 20
        done
      '';
      Restart = "always";
      RestartSec = 20;
    };
    Install.WantedBy = lib.optional valkrie "default.target";
  };

  # What's sent to razy from your phone (Valkrie's Send), into ~/dl/valkrie, a text onto
  # the clipboard too: straight from the phone through Tailscale (Taildrop; razy's operator is you,
  # see nixos.nix), and what waited on timy's Valkrie server while razy was off (its /inbox, asked
  # every 20 seconds). It listens on nothing, and timy can't push here.
  systemd.user.services.valkrie-receive = {
    Unit.Description = "Valkrie: what's sent to razy, into ~/dl/valkrie";
    Service = {
      ExecStart = pkgs.writeShellScript "valkrie-receive" ''
        export PATH=${lib.makeBinPath [pkgs.coreutils pkgs.findutils pkgs.gnugrep pkgs.curl pkgs.jq pkgs.wl-clipboard pkgs.libnotify]}:/run/current-system/sw/bin
        d="$HOME/dl/valkrie"
        hub=http://100.64.0.4:7878
        mkdir -p "$d"
        # A file that's come: a text ("Text from <who> <when>.txt", as the phone and timy name
        # one) onto the clipboard, and a notification either way.
        took() {
          n=$(basename "$1")
          case $n in
            "Text from "*.txt)
              who=''${n#Text from }
              who=''${who%% *}
              for kv in $(systemctl --user show-environment | grep -E '^(WAYLAND_DISPLAY|DISPLAY)='); do export "$kv"; done
              if wl-copy --type 'text/plain;charset=utf-8' < "$1" >/dev/null 2>&1; then
                notify-send -a Valkrie "Text from $who" "Copied: $(head -c 80 "$1")"
              else
                notify-send -a Valkrie "Text from $who" "$(head -c 80 "$1")"
              fi
              ;;
            *) notify-send -a Valkrie "$n from your phone" "Saved to $1" ;;
          esac
        }
        # Straight from the phone: Tailscale holds it until it's collected.
        (
          while :; do
            before=$(ls -A "$d" | sort)
            tailscale file get --wait --conflict=rename "$d" || sleep 10
            comm -13 <(echo "$before") <(ls -A "$d" | sort) | while IFS= read -r n; do took "$d/$n"; done
          done
        ) &
        # Sent through timy while razy was off.
        while :; do
          curl -sf -m 10 "$hub/inbox" | jq -c '.items[]?' | while IFS= read -r it; do
            id=$(jq -r .id <<<"$it")
            if [ "$(jq -r .kind <<<"$it")" = text ]; then
              p="$d/Text from $(jq -r .from <<<"$it") $(date '+%Y-%m-%d %H%M%S').txt"
              jq -j .text <<<"$it" > "$p"
            else
              name=$(jq -r .name <<<"$it")
              p="$d/$name"
              k=2
              case $name in ?*.*) stem=''${name%.*} ext=.''${name##*.} ;; *) stem=$name ext= ;; esac
              while [ -e "$p" ]; do p="$d/$stem ($k)$ext"; k=$((k+1)); done
              curl -sf -m 3600 -o "$p.part" "$hub/inbox/$id" || { rm -f "$p.part"; continue; }
              want=$(jq -r '.sha256 // empty' <<<"$it")
              if [ -n "$want" ] && [ "$(sha256sum < "$p.part" | cut -d' ' -f1)" != "$want" ]; then rm -f "$p.part"; continue; fi
              mv "$p.part" "$p"
            fi
            curl -sf -m 10 -X DELETE "$hub/inbox/$id" >/dev/null
            took "$p"
          done
          sleep 20
        done
      '';
      Restart = "always";
      RestartSec = 20;
    };
    Install.WantedBy = lib.optional valkrie "default.target";
  };
}
