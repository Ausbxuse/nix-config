#!/usr/bin/env bash
# Claude Code / Codex lifecycle hook -> workbench window state.
#
# Registered (by home.activation.configureClaudeHooks) for SessionStart,
# UserPromptSubmit, PreToolUse, Notification, Stop, StopFailure and SessionEnd
# in ~/.claude/settings.json. Claude Code pipes the event as JSON on stdin and
# hooks inherit the pane's environment, so $TMUX_PANE points at the window to
# mark. Claude hooks own its lifecycle state; Codex uses the same hook format
# and workbench.sh also reads its transcript for input requests and aborts
# (see sync_agent_states).
#
# It runs on every tool call, so it reads with shell builtins, and a call
# that changes nothing (already working, same transcript) asks tmux once and
# stops there.
set -euo pipefail

[[ -n "${TMUX_PANE:-}" ]] || exit 0
command -v tmux >/dev/null 2>&1 || exit 0

payload=""
[[ -t 0 ]] || IFS= read -r -d '' payload || true

# A top-level string field: the first occurrence, as the event's own fields
# come before tool_input (which may quote anything).
json_field() {
  local re='"'"$1"'"[[:space:]]*:[[:space:]]*"([^"]*)"'
  [[ "$payload" =~ $re ]] && printf '%s' "${BASH_REMATCH[1]}"
  return 0
}

event="$(json_field hook_event_name)"
[[ -n "$event" ]] || exit 0

# The agent process this event belongs to: nearest Claude/Codex ancestor
# (or node, for npm installs). Guards against a nested `claude -p` launched
# from inside a tool call stealing the window's state: whichever agent
# registered first keeps it while it lives.
owner_pid=""
pid="$$"
for _ in 1 2 3 4 5 6; do
  stat="" comm=""
  read -r stat <"/proc/$pid/stat" 2>/dev/null || true
  read -ra fields <<<"${stat##*) }"
  pid="${fields[1]:-}"
  [[ -n "$pid" && "$pid" != 0 && "$pid" != 1 ]] || break
  read -r comm <"/proc/$pid/comm" 2>/dev/null || true
  case "$comm" in
    claude* | .claude* | codex* | .codex* | node) owner_pid="$pid"; break ;;
  esac
done
[[ -n "$owner_pid" ]] || owner_pid="$PPID"

IFS=$'\037' read -r registered current_state current_summary current_file \
  <<<"$(tmux display -p -t "$TMUX_PANE" $'#{@agent-hook-pid}\037#{@agent-state}\037#{@agent-summary}\037#{@agent-session-file}' 2>/dev/null || true)" || true
if [[ -n "$registered" && "$registered" != "$owner_pid" && -d "/proc/$registered" ]]; then
  exit 0
fi

state=""
summary=""
case "$event" in
  SessionStart)
    state=idle summary=ready
    ;;
  UserPromptSubmit)
    state=running summary=working
    ;;
  # Covers resuming after an approval or a deny-with-message, which emit no
  # dedicated event: the next tool call is the first sign Claude moved on.
  PreToolUse)
    state=running summary=working
    ;;
  Notification)
    case "$(json_field notification_type)" in
      permission_prompt) state=waiting summary="needs approval" ;;
      elicitation_dialog | elicitation_url_dialog | agent_needs_input)
        state=waiting summary="needs input"
        ;;
      # idle_prompt fires a minute after Stop already marked the window done;
      # the rest (auth, quota) say nothing about this window's work.
      *) exit 0 ;;
    esac
    ;;
  Stop)
    state=done summary=finished
    ;;
  StopFailure)
    state=blocked summary=error
    ;;
  SessionEnd)
    tmux set-option -w -t "$TMUX_PANE" -u @agent-hook-pid 2>/dev/null || true
    # Exiting must not erase a failure or turn unfinished work green.
    current_state="$(tmux show-options -wqv -t "$TMUX_PANE" @agent-state 2>/dev/null || true)"
    case "$current_state" in
      running | busy | waiting | needs-input) state=blocked summary=canceled ;;
      *) exit 0 ;;
    esac
    ;;
  *)
    exit 0
    ;;
esac

# Nothing to change: this agent already holds the window, at work, on this transcript.
transcript="$(json_field transcript_path)"
if [[ "$state" == running && "$current_state" == running && "$current_summary" == working &&
  "$registered" == "$owner_pid" && (-z "$transcript" || "$transcript" == "$current_file") ]]; then
  exit 0
fi

if [[ "$event" != SessionEnd ]]; then
  tmux set-option -w -t "$TMUX_PANE" @agent-hook-pid "$owner_pid" 2>/dev/null || true
  # The hook knows the exact transcript, including two agents in one cwd.
  if [[ -n "$transcript" && -f "$transcript" ]]; then
    previous="$(tmux show-options -wqv -t "$TMUX_PANE" @agent-session-file 2>/dev/null || true)"
    if [[ "$transcript" != "$previous" ]]; then
      tmux set-option -w -t "$TMUX_PANE" @agent-session-file "$transcript" 2>/dev/null || true
      tmux set-option -w -t "$TMUX_PANE" -u @agent-session-sig 2>/dev/null || true
    fi
    tmux set-option -w -t "$TMUX_PANE" @agent-session-scan "$EPOCHSECONDS" 2>/dev/null || true
  fi
fi

TMUX_WORKBENCH_TARGET_PANE="$TMUX_PANE" \
  "$HOME/.local/bin/tmux/workbench.sh" state "$state" "$summary" 2>/dev/null || true
