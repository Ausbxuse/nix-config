#!/usr/bin/env bash
# Herdr-style agent list, one per session, kept above the current agent
# window's side shell by reading-width.sh: one row per workbench window with
# its number, name, state and the workbench's one-line summary. Colours match
# the status bar's window numbers: green ready, blue working, yellow needs
# input, red failed, grey idle by hand.
#
# The highlighted row is the current window until the list is focused (Alt+K
# from the shell below). Then j/k or the arrows move it, g/G jump to the ends,
# Enter or l opens that agent, r renames it (the usual rename prompt,
# prefilled), and Esc, q, h or Ctrl+C return to the current agent.
# Redraws only when something changed.
#
# One tmux call a second while on screen; a hidden list asks every
# $hidden_poll seconds, and tmux.conf's hooks wake the lists (USR1) when a
# window comes into view.
set -uo pipefail

tmux_bin="${TMUX_BIN:-tmux}"
pane="${TMUX_PANE:?agent-bar must run inside tmux}"

printf '\e[?25l'
trap 'printf "\e[?25h"' EXIT
hidden_poll="${AGENT_BAR_HIDDEN_POLL:-10}"
redraw=1
trap 'redraw=1' WINCH USR1

sel="" sel_window=""
ids=() agents=()

# One row, appended to $out (no subshell per row); plain text decides the
# cut, so colour codes never count.
row() {
  local selected="$1" mark="$2" index="$3" name="$4" state="$5" manual="$6" bell="$7" summary="$8" width="$9"
  local colour word head plain rest pad

  if [[ -n "$manual" ]]; then
    colour=8 word=idle
  else
    case "$state" in
      waiting | needs-input) colour=3 word=input ;;
      blocked | error) colour=1 word=failed ;;
      running | busy) colour=4 word=working ;;
      done | idle | ready) colour=2 word="$state" ;;
      *) if [[ -n "$bell" ]]; then colour=3; else colour=2; fi; word="${state:-ready}" ;;
    esac
  fi
  # Generic summaries only repeat the state.
  case "$summary" in "$word" | "$state" | ready | working | done | idle) summary="" ;; esac

  printf -v head '%s%2s %-12.12s ● %-7s' "$mark" "$index" "$name" "$word"
  head="${head:0:width}"
  rest=$((width - ${#head} - 1))
  if ((rest > 0)) && [[ -n "$summary" ]]; then summary="${summary:0:rest}"; else summary=""; fi
  plain="$head${summary:+ $summary}"
  printf -v pad '%*s' $((width - ${#plain})) ''

  # The highlighted row is plain reverse video, like any list selection.
  if [[ "$selected" == 1 ]]; then
    out+=$'\e[7m'"$plain$pad"$'\e[27m'
    return
  fi
  out+="${head:0:16}"$'\e[3'"$colour"m"${head:16}"$'\e[39m'
  [[ -n "$summary" ]] && out+=$' \e[90m'"$summary"$'\e[39m'
  out+="$pad"
}

# tmux's own rename prompt, so the workbench rename hooks run as usual. The
# prefill is format-expanded, hence the doubled #.
rename() {
  local id name=""
  [[ -n "$sel" ]] || return 0
  while IFS="|" read -r id _ name _; do [[ "$id" == "$sel" ]] && break; name=""; done <<<"$list"
  "$tmux_bin" command-prompt -I "${name//#/##}" -p "rename:" "rename-window -t '$sel' -- \"%%%\"" 2>/dev/null
}

focus_agent() {
  local agent
  agent="$("$tmux_bin" display -p -t "$1" '#{@agent-pane}' 2>/dev/null)"
  [[ -n "$agent" ]] && "$tmux_bin" select-pane -t "$agent" 2>/dev/null
}

move() {
  local i n="${#ids[@]}"
  ((n)) || return 0
  for i in "${!ids[@]}"; do [[ "${ids[$i]}" == "$sel" ]] && break; done
  case "$1" in
    down) ((i < n - 1)) && ((i++)) ;;
    up) ((i > 0)) && ((i--)) ;;
    top) i=0 ;;
    bottom) i=$((n - 1)) ;;
  esac
  sel="${ids[$i]}"
  redraw=1
}

# Ctrl+C would end the list and leave a dead pane; treat it like Esc.
trap 'sel="$self" redraw=1; focus_agent "$self"' INT

self=""
last=""
while :; do
  # This pane's place and its session's windows, in one tmux call.
  reply="$("$tmux_bin" display -p -t "$pane" '#{window_id}|#{session_name}|#{window_active}|#{session_attached}|#{pane_width}' \; \
    list-windows -t "$pane" -F '#{window_id}|#{window_index}|#{window_name}|#{@agent-state}|#{@agent-manual-idle}|#{window_bell_flag}|#{@agent-summary}|#{@task-root}' 2>/dev/null)" || exit 0
  info="${reply%%$'\n'*}"
  list=""
  [[ "$reply" == *$'\n'* ]] && list="${reply#*$'\n'}"
  IFS='|' read -r self session active attached width <<<"$info"

  # Hidden lists keep drawing, less often, and are woken when shown; the
  # highlight returns to this window whenever it is not on screen.
  wait=1
  if [[ "$active" != 1 || "$attached" == 0 ]]; then
    [[ "$sel" == "$self" ]] || redraw=1
    sel="$self"
    wait="$hidden_poll"
  fi
  if :; then
    if ((redraw)) || [[ "$list|$width|$sel" != "$last" ]]; then
      redraw=0
      ids=()
      while IFS='|' read -r id _ _ _ _ _ _ root; do
        [[ -n "$root" ]] && ids+=("$id")
      done <<<"$list"
      [[ " ${ids[*]} " == *" $sel "* ]] || sel="$self"
      last="$list|$width|$sel"
      out=$'\e[H'
      while IFS='|' read -r id index name state manual bell summary root; do
        [[ -n "$root" ]] || continue
        mark=" " selected=0
        [[ "$id" == "$self" ]] && mark="▸"
        [[ "$id" == "$sel" ]] && selected=1
        [[ "$bell" == 1 ]] || bell=""
        row "$selected" "$mark" "$index" "$name" "$state" "$manual" "$bell" "$summary" "$width"
        out+=$'\e[K\n'
      done <<<"$list"
      printf '%s\e[J' "${out%$'\n'}"
    fi
  fi

  key=""
  if IFS= read -rsn1 -t "$wait" key; then
    if [[ "$key" == $'\e' ]]; then
      rest=""
      IFS= read -rsn2 -t 0.02 rest || true
      key+="$rest"
    fi
    case "$key" in
      j | $'\e[B') move down ;;
      k | $'\e[A') move up ;;
      g) move top ;;
      G) move bottom ;;
      r) rename ;;
      "" | l | $'\e[C')
        if [[ -n "$sel" && "$sel" != "$self" ]]; then
          "$tmux_bin" select-window -t "$sel" 2>/dev/null && focus_agent "$sel"
        else
          focus_agent "$self"
        fi
        ;;
      $'\e' | q | h | $'\e[D') sel="$self" redraw=1; focus_agent "$self" ;;
    esac
  fi
done
