#!/usr/bin/env bash
# The status bar's right-hand readings (temperatures, fan and room loudness,
# memory, battery and its time left), computed every few seconds by one
# long-lived process (tmux-status-info.service) and handed to tmux as
# @status-info-light / @status-info-dark, which the themes show.
#
# They used to be #() jobs, which tmux reruns whenever it redraws the bar in a
# new second (format.c: a job runs again once its last run is in an earlier
# second, and a finished job redraws the bar), so with agents at work each ran
# every second: about 30 processes a second between them. Here everything is
# read with shell builtins; tmux is only told when a reading changes, and
# nvidia-smi (docked razy, desktops) runs every gpu_every seconds.
set -uo pipefail

tmux_bin="${TMUX_BIN:-tmux}"
interval="${TMUX_STATUS_INFO_INTERVAL:-2}"
gpu_every="${TMUX_STATUS_INFO_GPU_INTERVAL:-10}"
battery_time_cache="${TMUX_BATTERY_TIME_CACHE:-${XDG_CACHE_HOME:-$HOME/.cache}/tmux/battery-time}"
docked_marker="${TMUX_DOCKED_MARKER:-/etc/nixos/docked}"
host="${TMUX_STATUS_HOSTNAME:-${HOSTNAME%%.*}}"

# A forkless sleep: read times out on a pipe nobody writes to.
exec {sleep_fd}<> <(:)
nap() { read -rt "$1" -u "$sleep_fd" _ || true; }
declare -A dead_fans=()

# The first chip line `sensors` would match, as statusbar/cpu looked for them.
cpu_temp_file() {
  local label pattern f
  for pattern in "Package id 0" "Tctl" "Core 0"; do
    for f in /sys/class/hwmon/hwmon*/temp*_label; do
      read -r label <"$f" 2>/dev/null || continue
      [[ "$label" == "$pattern" ]] && { printf '%s\n' "${f%_label}_input"; return; }
    done
  done
  for f in /sys/class/hwmon/hwmon*/temp1_input; do
    [[ -e "${f%_input}_label" ]] || { printf '%s\n' "$f"; return; }
  done
}
cpu_file="$(cpu_temp_file)"

read_int() {
  local v=""
  read -r v <"$1" 2>/dev/null
  [[ "$v" =~ ^-?[0-9]+$ ]] && printf -v "$2" '%s' "$v" || printf -v "$2" ''
}

# One decimal of x/1024, as printf "%.1f" of it.
tenths() {
  local t=$((($1 * 10 + 512) / 1024))
  printf -v "$2" '%d.%d' $((t / 10)) $((t % 10))
}

temp_colour() {
  local t="$1" ok="$2" warn="$3" hot="$4" crit="$5"
  if ((t <= 60)); then printf -v colour '%s' "$ok"
  elif ((t <= 84)); then printf -v colour '%s' "$warn"
  elif ((t <= 95)); then printf -v colour '%s' "$hot"
  else printf -v colour '%s' "$crit"; fi
}

# Appends a temperature to $out in the current theme's colours.
temp() {
  if [[ -n "$2" ]]; then
    temp_colour "$2" "$ok" "$warn" "$hot" "$crit"
    printf -v t '#[fg=%s]%s%2s°C' "$colour" "$1" "$2"
  else
    printf -v t '#[fg=%s]%sN/A' "$crit" "$1"
  fi
  out+="$t"
}

gpu="" gpu_at=0 sent_at=0
battery=""
for b in /sys/class/power_supply/BAT*; do [[ -e "$b/capacity" ]] && { battery="$b"; break; }; done
last_light="" last_dark=""

while :; do
  now="$EPOCHSECONDS"

  cpu=""
  if [[ -n "$cpu_file" ]]; then
    read_int "$cpu_file" cpu
    [[ -n "$cpu" ]] && cpu=$((cpu / 1000))
  fi
  docked=0
  [[ "$host" == razy && -f "$docked_marker" ]] && docked=1
  if [[ "$host" != razy || "$docked" == 1 ]] && command -v nvidia-smi >/dev/null; then
    if ((now - gpu_at >= gpu_every)); then
      gpu="$(nvidia-smi --query-gpu=temperature.gpu --format=csv,noheader,nounits 2>/dev/null)"
      gpu="${gpu%%$'\n'*}"
      [[ "$gpu" =~ ^[0-9]+$ ]] || gpu=""
      gpu_at="$now"
    fi
  else
    gpu=""
  fi

  # Always-on servers: fastest fan and the room's loudness (server-sensors.sh).
  sensors=""
  fan=0 have_fan=0
  for f in /sys/class/hwmon/hwmon*/fan*_input; do
    [[ -z "${dead_fans[$f]:-}" ]] || continue
    read_int "$f" rpm
    # razy's ACPI fans fail every read (EIO), each logging six ACPI errors: once is enough.
    [[ -n "$rpm" ]] || { dead_fans[$f]=1; continue; }
    have_fan=1
    ((rpm > fan)) && fan=$rpm
  done
  ((have_fan)) && sensors="F$(((fan + 50) / 1000)).$(((fan + 50) % 1000 / 100))k"
  if [[ -r /var/lib/server-mic/mic.prom ]]; then
    up="" ts="" db=""
    while read -r key value; do
      case "$key" in
        server_mic_up) up="$value" ;;
        server_mic_last_sample_timestamp_seconds) ts="${value%.*}" ;;
        server_mic_rms_dbfs) db="${value%.*}" ;;
      esac
    done </var/lib/server-mic/mic.prom
    if [[ "$up" == 1 && "$ts" =~ ^[0-9]+$ && -n "$db" ]] && ((now - ts < 120)); then
      sensors="${sensors:+$sensors }${db}dB"
    fi
  fi
  [[ -n "$sensors" ]] && sensors+=" "

  total="" avail=""
  while read -r key value _; do
    case "$key" in
      MemTotal:) total="$value" ;;
      MemAvailable:) avail="$value"; break ;;
    esac
  done </proc/meminfo
  memory=""
  if [[ -n "$total" && -n "$avail" ]]; then
    total_mib=$((total / 1024)) used_mib=$(((total - avail) / 1024))
    if ((total_mib >= 1048576)); then
      unit=T
      tenths $((used_mib / 1024)) used_s; tenths $((total_mib / 1024)) total_s
    else
      unit=G
      tenths "$used_mib" used_s; tenths "$total_mib" total_s
    fi
    memory="$used_s/$total_s$unit"
  fi

  capacity="" bstatus=""
  if [[ -n "$battery" ]]; then
    read_int "$battery/capacity" capacity
    read -r bstatus <"$battery/status" 2>/dev/null || bstatus=""
  fi
  battery_time=""
  [[ -r "$battery_time_cache" ]] && battery_time="$(<"$battery_time_cache")"

  for theme in light dark; do
    if [[ "$theme" == light ]]; then
      ok="#40a02b" warn="#df8e1d" hot="#fe640b" crit="#d20f39" mem="#1e66f5"
    else
      ok="#9ece6a" warn="#f4bf75" hot="#f69c5e" crit="#ff2640" mem="#89ddff"
    fi
    out=""
    if [[ "$host" == razy ]]; then
      if ((docked)); then
        out+="#[fg=$ok]docked "; temp C "$cpu"; out+=" "; temp G "$gpu"
      else
        out+="#[fg=$warn]mobile "; temp C "$cpu"
      fi
    else
      temp C "$cpu"
      [[ -n "$gpu" ]] && { out+=" "; temp G "$gpu"; }
    fi
    out+=" $sensors"
    [[ -n "$memory" ]] && out+="#[fg=$mem,bg=default,bold]#[nobold]#[fg=$mem]$memory"
    out+=" #[bg=default]"
    if [[ -n "$capacity" ]]; then
      case "$bstatus" in
        Discharging)
          if ((capacity < 20)); then out+="#[fg=$crit]$capacity%"
          elif ((capacity < 50)); then out+="#[fg=$warn]$capacity%"
          elif ((capacity < 90)); then out+="#[fg=$ok]$capacity%"
          else out+="#[fg=$ok]#"; fi
          ;;
        Charging)
          if ((capacity < 20)); then out+="#[fg=$crit]$capacity%"
          elif ((capacity < 60)); then out+="#[fg=$warn]$capacity%"
          elif ((capacity < 100)); then out+="#[fg=$ok]$capacity%"
          else out+="#[fg=$ok,bold]$capacity%"; fi
          ;;
        Full) out+="#[fg=$ok,bold]#" ;;
        *) out+="?" ;;
      esac
    else
      out+="?"
    fi
    out+="$battery_time"
    printf -v "info_$theme" '%s' "$out"
  done

  # Resent now and then too: a restarted server starts without them.
  if [[ "$info_light" != "$last_light" || "$info_dark" != "$last_dark" ]] || ((now - sent_at >= 60)); then
    if "$tmux_bin" set -g @status-info-light "$info_light" \; set -g @status-info-dark "$info_dark" 2>/dev/null; then
      last_light="$info_light" last_dark="$info_dark" sent_at="$now"
    else
      # No server yet (or it was restarted): try again later, then resend.
      last_light="" last_dark=""
      nap 10
      continue
    fi
  fi
  nap "$interval"
done
