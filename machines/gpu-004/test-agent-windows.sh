#!/usr/bin/env bash
# Exercise the real tmux operations on a private socket, including grouped terminals.
set -euo pipefail
unset TMUX TMUX_PANE
work=$(mktemp -d)
export TMUX_TMPDIR="$work"
trap 'tmux kill-server 2>/dev/null || true' EXIT
ln -s /usr/bin/sleep "$work/codex"
ln -s /usr/bin/sleep "$work/claude"
tmux -f /dev/null new-session -ds main -n one "$work/codex 90"
tmux set -g base-index 1
tmux split-window -dt main "$work/codex 90"
tmux split-window -dt main "sleep 90"
tmux new-window -dt main:4 -n watch "sleep 90"
tmux new-session -ds main-terms -n term "$work/claude 90"
tmux new-session -ds main-terms-123 -t main-terms
tmux new-session -ds other -n untouched "sleep 90"
tmux split-window -dt other "sleep 90"
script="$(dirname "$0")/agent-windows.py"
sleep 0.25
python3 "$script"
windows() { tmux list-windows -t main -F '#{window_index} #{window_name} #{window_panes}'; }
windows
[[ $(windows) == $'1 one 1\n2 one-2 1\n3 term 1\n4 watch 1' ]]
[[ $(tmux list-panes -t other | wc -l) == 2 ]]
[[ $(tmux list-panes -t main-terms -F '#{window_id}') == "$(tmux list-panes -t main-terms-123 -F '#{window_id}')" ]]
tmux swap-window -d -s main:1 -t main:3
python3 "$script"
[[ $(windows) == $'1 term 1\n2 one-2 1\n3 one 1\n4 watch 1' ]]
[[ $(tmux list-panes -s -t main -F '#{pane_id} #{@agent-pane}' | awk '$1==$2 {n++} END {print n}') == 3 ]]
