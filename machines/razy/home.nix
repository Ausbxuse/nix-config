{
  config,
  lib,
  pkgs,
  inputs,
  ...
}: let
  defaultLocalModel = "qwen3.6:27b";
in {
  imports = [
    ../../modules/home/gnome-tweaks.nix
    ../../modules/home/codex-local.nix
    ../../modules/home/ollama-agent.nix
  ];

  my.codexLocal = {
    enable = false;
    localModel = defaultLocalModel;
    models = [defaultLocalModel];
  };

  home.packages = [
    # valerie: the GPUI workspace app (~/src/public/valerie); brings its .desktop entry and icon.
    inputs.valerie.packages.${pkgs.stdenv.hostPlatform.system}.default
    pkgs.wechat
  ];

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
    Install.WantedBy = ["default.target"];
  };

  # Server mode on AC (see razy-inhibit-lid-suspend-while-docked): never
  # suspend when idle while plugged in; on battery, as everywhere else.
  dconf.settings."org/gnome/settings-daemon/plugins/power".sleep-inactive-ac-type = lib.mkForce "nothing";

  programs.firefox.profiles.betterfox.extraConfig = lib.mkAfter ''
    user_pref("browser.uidensity", 1);
  '';

  # razy's vital signs in Valkrie's drawer, like the other machines'. timy reads those over SSH,
  # but may not reach razy, so razy sends its own to timy's server every 20 seconds: the lines
  # of READ in valkrie's desktop/src/machines.rs (keep the two alike), nothing else.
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
            command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi --query-gpu=name,temperature.gpu,utilization.gpu,memory.used,memory.total --format=csv,noheader,nounits | sed 's/^/G /'
          } | curl -s -m 10 -o /dev/null --data-binary @- http://100.64.0.4:7878/machines/report || true
          sleep 20
        done
      '';
      Restart = "always";
      RestartSec = 20;
    };
    Install.WantedBy = ["default.target"];
  };

  # What's sent to razy from your phone (Valkrie's Send), into ~/Downloads/Valkrie, a text onto
  # the clipboard too: straight from the phone through Tailscale (Taildrop; razy's operator is you,
  # see nixos.nix), and what waited on timy's Valkrie server while razy was off (its /inbox, asked
  # every 20 seconds). It listens on nothing, and timy can't push here.
  systemd.user.services.valkrie-receive = {
    Unit.Description = "Valkrie: what's sent to razy, into ~/Downloads/Valkrie";
    Service = {
      ExecStart = pkgs.writeShellScript "valkrie-receive" ''
        export PATH=${lib.makeBinPath [pkgs.coreutils pkgs.findutils pkgs.gnugrep pkgs.curl pkgs.jq pkgs.wl-clipboard pkgs.libnotify]}:/run/current-system/sw/bin
        d="$HOME/Downloads/Valkrie"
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
    Install.WantedBy = ["default.target"];
  };
}
