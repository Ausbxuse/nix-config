#!/usr/bin/env bash
# Alt-d between an agent window and its paired terminal in two or three tmux
# calls. `workbench.sh pair-toggle` does the same with some 25 calls (it also
# re-mirrors window names, which the rename hooks keep anyway); it takes over
# whenever the pair doesn't check out here, and for Agent Hub's plain windows.
set -uo pipefail

tmux_bin="${TMUX_BIN:-tmux}"
window="${TMUX_WORKBENCH_WINDOW:-}"

slow() {
  exec "$HOME/.local/bin/tmux/workbench.sh" pair-toggle
}

# Names go into tmux command strings below in single quotes.
plain() {
  local v
  for v in "$@"; do
    [[ -n "$v" && "$v" != *[\'\\]* ]] || return 1
  done
}

[[ -n "$window" ]] || slow
IFS=$'\037' read -r session root term_session term_window paired workbench_session workbench_window < <(
  "$tmux_bin" display -p -t "$window" $'#{session_name}\037#{@task-root}\037#{@term-session}\037#{@term-window}\037#{@paired-terminal}\037#{@workbench-session}\037#{@workbench-window}' 2>/dev/null
) || slow

if [[ -n "$root" ]]; then
  # Agent window -> its terminal, if that window is still its pair (tmux
  # checks the terminal window's options and switches in the same call).
  [[ -d "$root" && "$term_session" != "$session" && "$term_session" != @* ]] || slow
  plain "$term_session" "$term_window" "$window" || slow
  reply="$("$tmux_bin" if -F -t "$term_window" \
    "#{&&:#{==:#{@paired-terminal},1},#{==:#{@workbench-window},$window}}" \
    "switch-client -t '$term_session' ; select-window -t '$term_window'" \
    "display -p unpaired" 2>/dev/null)" || slow
  [[ "$reply" != unpaired ]] || slow
  exit 0
fi

[[ "$paired" == 1 && -n "$workbench_session" && -n "$workbench_window" ]] || slow
# Terminal -> its agent window, with the agent pane focused: the window's
# root and its panes' roles first, as workbench.sh's fast path checks them.
reply="$("$tmux_bin" display -p -t "$workbench_window" $'#{@task-root}\037#{@agent-pane}' \; \
  list-panes -t "$workbench_window" -F $'#{pane_id}\037#{@pane-role}\037#{@workbench-window}' 2>/dev/null)" || slow
IFS=$'\037' read -r workbench_root agent <<<"${reply%%$'\n'*}"
[[ -n "$workbench_root" && -d "$workbench_root" && -n "$agent" ]] || slow
[[ $'\n'"$reply"$'\n' == *$'\n'"$agent"$'\037'agent$'\037'"$workbench_window"$'\n'* ]] || slow

"$tmux_bin" switch-client -t "$workbench_session" \; select-window -t "$workbench_window" \; \
  select-pane -t "$agent" \; set -w -t "$workbench_window" @focus-pane "$agent" \; \
  set -w -t "$workbench_window" @primary agent 2>/dev/null || slow
