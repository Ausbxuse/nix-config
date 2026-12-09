#!/usr/bin/env bash
set -euo pipefail

tmux_bin="${TMUX_BIN:-tmux}"
agent_cmd="${AGENT_CMD:-codex}"
workbench_bin="${WORKBENCH_BIN:-$HOME/.local/bin/tmux/workbench.sh}"
home_dir="${HOME:?}"
state_dir="${XDG_STATE_HOME:-$HOME/.local/state}/tmux-workbench"
preview_dir="$state_dir/previews"
event_dir="$state_dir/events"
sync_dir="$state_dir/sync"

fail() {
  printf '%s\n' "$1" >&2
  exit 1
}

# The helpers below run every second in status-loop, so they use builtins
# rather than mkdir, date and tr processes where they can.
ensure_preview_dir() {
  [[ -d "$preview_dir" ]] || mkdir -p "$preview_dir"
}

ensure_event_dir() {
  [[ -d "$event_dir" ]] || mkdir -p "$event_dir"
}

ensure_sync_dir() {
  [[ -d "$sync_dir" ]] || mkdir -p "$sync_dir"
}

now_epoch() {
  printf '%s\n' "$EPOCHSECONDS"
}

now_millis() {
  local us="${EPOCHREALTIME//[!0-9]/}"
  printf '%s\n' "${us:0:${#us}-3}"
}

sync_interval_ms() {
  if [[ "${WORKBENCH_SYNC_INTERVAL_MS:-}" =~ ^[0-9]+$ && "${WORKBENCH_SYNC_INTERVAL_MS:-}" -gt 0 ]]; then
    printf '%s\n' "$WORKBENCH_SYNC_INTERVAL_MS"
    return
  fi

  if [[ "${WORKBENCH_SYNC_INTERVAL_SECS:-}" =~ ^[0-9]+$ && "${WORKBENCH_SYNC_INTERVAL_SECS:-}" -gt 0 ]]; then
    printf '%s\n' "$((WORKBENCH_SYNC_INTERVAL_SECS * 1000))"
    return
  fi

  printf '300\n'
}

current_session() {
  local pane

  if [[ -n "${TMUX_WORKBENCH_SESSION:-}" ]]; then
    printf '%s\n' "$TMUX_WORKBENCH_SESSION"
    return
  fi

  pane="$(context_pane || true)"
  if [[ -n "$pane" ]]; then
    "$tmux_bin" display -p -t "$pane" '#{session_name}'
    return
  fi

  "$tmux_bin" display -p '#{session_name}'
}

current_window() {
  local pane

  if [[ -n "${TMUX_WORKBENCH_WINDOW:-}" ]]; then
    printf '%s\n' "$TMUX_WORKBENCH_WINDOW"
    return
  fi

  pane="$(context_pane || true)"
  if [[ -n "$pane" ]]; then
    "$tmux_bin" display -p -t "$pane" '#{window_id}'
    return
  fi

  "$tmux_bin" display -p '#{window_id}'
}

current_pane() {
  if [[ -n "${TMUX_WORKBENCH_PANE:-}" ]]; then
    printf '%s\n' "$TMUX_WORKBENCH_PANE"
    return
  fi

  if [[ -n "${TMUX_PANE:-}" ]]; then
    printf '%s\n' "$TMUX_PANE"
    return
  fi

  "$tmux_bin" display -p '#{pane_id}'
}

context_pane() {
  local pane="${TMUX_WORKBENCH_PANE:-${TMUX_PANE:-}}"

  [[ -n "$pane" ]] || return 1
  pane_exists "$pane" || return 1
  printf '%s\n' "$pane"
}

window_option() {
  "$tmux_bin" show-options -wqv -t "$1" "$2" 2>/dev/null || true
}

set_window_option() {
  "$tmux_bin" set-option -wq -t "$1" "$2" "$3"
}

unset_window_option() {
  "$tmux_bin" set-option -wqu -t "$1" "$2" 2>/dev/null || true
}

pane_option() {
  "$tmux_bin" show-options -pqv -t "$1" "$2" 2>/dev/null || true
}

set_pane_option() {
  "$tmux_bin" set-option -pq -t "$1" "$2" "$3"
}

unset_pane_option() {
  "$tmux_bin" set-option -pqu -t "$1" "$2" 2>/dev/null || true
}

set_workbench_window_options() {
  local window="$1"

  [[ -n "$window" ]] || return 0
  window_exists "$window" || return 0
  "$tmux_bin" set-option -wq -t "$window" remain-on-exit on 2>/dev/null || true
}

pane_exists() {
  local pane="$1" resolved

  resolved="$("$tmux_bin" display -p -t "$pane" '#{pane_id}' 2>/dev/null || true)"
  [[ -n "$resolved" && "$resolved" == "$pane" ]]
}

pane_in_window() {
  local pane="$1" window="$2" pane_window

  pane_exists "$pane" || return 1
  pane_window="$("$tmux_bin" display -p -t "$pane" '#{window_id}' 2>/dev/null || true)"
  [[ "$pane_window" == "$window" ]]
}

pane_cwd() {
  local pane="$1" fallback="${2:-$home_dir}" cwd

  cwd="$("$tmux_bin" display -p -t "$pane" '#{pane_current_path}' 2>/dev/null || true)"
  if [[ -n "$cwd" && -d "$cwd" ]]; then
    printf '%s\n' "$cwd"
  else
    printf '%s\n' "$fallback"
  fi
}

window_task_root() {
  local window="$1" root

  root="$(window_option "$window" @task-root)"
  [[ -n "$root" && -d "$root" ]] || return 1
  printf '%s\n' "$root"
}

is_workbench_window() {
  window_task_root "$1" >/dev/null
}

valid_terminal_session_name() {
  local session="$1" term_session="$2"

  [[ -n "$term_session" && "$term_session" != "$session" && "$term_session" != @* ]]
}

is_workbench_helper_session() {
  local session="${1:-}"

  [[ -n "$session" ]] || return 1
  [[ "$session" == "${WORKBENCH_PARK_SESSION:-__workbench-park}" ]] && return 0
  [[ "$session" == *-terms ]] && return 0
  return 1
}

is_paired_terminal_window() {
  local window="$1" paired workbench_window

  [[ -n "$window" ]] || return 1
  paired="$(window_option "$window" @paired-terminal)"
  [[ "$paired" == 1 ]] || return 1
  is_workbench_window "$window" && return 1
  workbench_window="$(window_option "$window" @workbench-window)"
  [[ -n "$workbench_window" && "$workbench_window" != "$window" ]]
}

is_paired_terminal_window_for() {
  local window="$1" workbench_window="$2"

  is_paired_terminal_window "$window" || return 1
  [[ "$(window_option "$window" @workbench-window)" == "$workbench_window" ]]
}

sync_paired_terminal_state() {
  local workbench_window="$1" term_window="${2:-}" state summary updated

  [[ -n "$workbench_window" ]] || return 0
  window_exists "$workbench_window" || return 0
  [[ -n "$term_window" ]] || term_window="$(window_option "$workbench_window" @term-window)"
  is_paired_terminal_window_for "$term_window" "$workbench_window" || return 0

  state="$(window_option "$workbench_window" @agent-state)"
  summary="$(window_option "$workbench_window" @agent-summary)"
  updated="$(window_option "$workbench_window" @agent-updated)"

  set_window_option "$term_window" @agent-state "${state:-idle}"
  set_window_option "$term_window" @agent-summary "${summary:-${state:-idle}}"
  set_window_option "$term_window" @agent-updated "${updated:-$(now_epoch)}"
}

sync_paired_window_name() (
  local window="${1:-}" mode="${2:-}" workbench_window term_window target_window="" source_name target_name
  local rename_lock

  [[ -n "$window" ]] || return 0
  window_exists "$window" || return 0
  source_name="$("$tmux_bin" display -p -t "$window" '#{window_name}' 2>/dev/null)" || return 0
  # Discard a queued notification if this window has already been renamed
  # again. This also prevents an old mirror's callback waiting on its own lock.
  [[ "$mode" != event || "$source_name" == "${3:-}" ]] || return 0

  # Pair identity survives a project directory being moved or removed.
  if [[ -n "$(window_option "$window" @task-root)" ]]; then
    workbench_window="$window"
    term_window="$(window_option "$workbench_window" @term-window)"
    if is_paired_terminal_window_for "$term_window" "$workbench_window"; then
      target_window="$term_window"
    fi
  elif is_paired_terminal_window "$window"; then
    term_window="$window"
    workbench_window="$(window_option "$term_window" @workbench-window)"
    window_exists "$workbench_window" || return 0
    [[ -n "$(window_option "$workbench_window" @task-root)" ]] || return 0
    [[ "$(window_option "$workbench_window" @term-window)" == "$term_window" ]] || return 0
    target_window="$workbench_window"
  else
    return 0
  fi

  # Mirroring emits another rename event. Ignore acknowledgements of the last
  # synced name so a delayed event cannot undo a newer rename on the other side.
  # Pair creation/recovery calls without event mode still repair stale names.
  if [[ "$mode" == event && "$(window_option "$workbench_window" @task-name)" == "$source_name" ]]; then
    return 0
  fi

  # Command and notification hooks can overlap. Serialize by pair on this
  # tmux server, but acknowledge mirrored events above without taking the lock:
  # their originating rename command may still be waiting for that hook.
  rename_lock="workbench-window-name-$workbench_window"
  "$tmux_bin" wait-for -L "$rename_lock"
  trap '"$tmux_bin" wait-for -U "$rename_lock" >/dev/null 2>&1 || true' EXIT

  source_name="$("$tmux_bin" display -p -t "$window" '#{window_name}' 2>/dev/null)" || return 0
  [[ "$mode" != event || "$source_name" == "${3:-}" ]] || return 0
  if [[ "$mode" == event && "$(window_option "$workbench_window" @task-name)" == "$source_name" ]]; then
    return 0
  fi
  if [[ -n "$target_window" ]]; then
    is_paired_terminal_window_for "$term_window" "$workbench_window" || return 0
    [[ "$(window_option "$workbench_window" @term-window)" == "$term_window" ]] || return 0
  fi
  set_window_option "$workbench_window" @task-name "$source_name"
  [[ -n "$target_window" ]] || return 0

  target_name="$("$tmux_bin" display -p -t "$target_window" '#{window_name}' 2>/dev/null || true)"
  [[ "$target_name" == "$source_name" ]] ||
    "$tmux_bin" rename-window -t "$target_window" -- "$source_name" 2>/dev/null || true
)

notify_agent_attention() {
  # Attention goes to the supervisor inbox, not the desktop: one JSON line per
  # finished / needs-input / failed / canceled transition. A supervising agent
  # watches the file and relays to the user; the bell still colors the window.
  local window="$1" state="$2" summary="$3" title where name task pane inbox

  case "$state" in
    done) title="Agent finished" ;;
    waiting | needs-input) title="Agent needs your input" ;;
    blocked | error)
      case "$summary" in
        aborted | interrupted | canceled | cancelled) title="Agent canceled" ;;
        *) title="Agent failed" ;;
      esac
      ;;
    *) return 0 ;;
  esac

  where="$("$tmux_bin" display -p -t "$window" '#{session_name}:#{window_index}' 2>/dev/null)" || return 0
  name="$("$tmux_bin" display -p -t "$window" '#{window_name}' 2>/dev/null || true)"
  pane="$(window_option "$window" @agent-pane)"
  task="$("$tmux_bin" display -p -t "${pane:-$window}" '#{pane_title}' 2>/dev/null || true)"
  inbox="${WORKBENCH_AGENT_INBOX:-${XDG_STATE_HOME:-$HOME/.local/state}/agent-inbox/events.jsonl}"
  mkdir -p "${inbox%/*}" 2>/dev/null || return 0
  printf '{"ts":"%s","window":"%s","name":"%s","task":"%s","state":"%s","title":"%s","summary":"%s"}\n' \
    "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$(json_text "$where")" "$(json_text "$name")" "$(json_text "$task")" \
    "$(json_text "$state")" "$(json_text "$title")" "$(json_text "$summary")" >>"$inbox" 2>/dev/null || true
}

json_text() {
  local s="$1"
  s="${s//\\/\\\\}"
  s="${s//\"/\\\"}"
  s="${s//$'\t'/ }"
  s="${s//$'\n'/ }"
  printf '%s' "$s"
}

set_agent_state_options() (
  local window="$1" state="$2" summary="$3" updated="$4" previous state_lock

  # Hooks and status polling can report the same transition concurrently.
  # Serialize the check/write so only one of them sends a desktop alert.
  state_lock="workbench-agent-state-$window"
  "$tmux_bin" wait-for -L "$state_lock"
  trap '"$tmux_bin" wait-for -U "$state_lock" >/dev/null 2>&1 || true' EXIT
  previous="$(window_option "$window" @agent-state)"

  set_window_option "$window" @agent-state "$state"
  set_window_option "$window" @agent-summary "$summary"
  set_window_option "$window" @agent-updated "$updated"
  sync_paired_terminal_state "$window"

  if [[ "$state" != "$previous" ]]; then
    # Alert once for the agent window, not again for its paired terminal.
    # Desktop services must not delay agent hooks or tmux status rendering.
    (
      trap - EXIT
      notify_agent_attention "$window" "$state" "$summary"
    ) </dev/null >/dev/null 2>&1 &
  fi
)

heal_workbench_pane() {
  local pane="$1" window="$2" role="$3"

  [[ -n "$pane" ]] || return 0
  pane_exists "$pane" || return 0
  set_pane_option "$pane" @pane-role "$role"
  set_pane_option "$pane" @workbench-window "$window"
}

heal_workbench_window() {
  local window="$1" session term_session default_term_session term_window
  local agent editor focus parked park_window

  is_workbench_window "$window" || return 0
  set_workbench_window_options "$window"

  unset_window_option "$window" @paired-terminal
  unset_window_option "$window" @workbench-session
  unset_window_option "$window" @workbench-window
  unset_window_option "$window" @term-root
  unset_window_option "$window" @parked-for

  agent="$(window_option "$window" @agent-pane)"
  editor="$(window_option "$window" @editor-pane)"
  focus="$(window_option "$window" @focus-pane)"
  parked="$(window_option "$window" @parked-primary-pane)"
  park_window="$(window_option "$window" @park-window)"

  heal_workbench_pane "$agent" "$window" agent
  if [[ -n "$editor" && "$editor" != "$agent" ]]; then
    if pane_exists "$agent" && pane_exists "$editor" && ! pane_in_window "$agent" "$window" && pane_in_window "$editor" "$window"; then
      "$tmux_bin" swap-pane -s "$editor" -t "$agent" 2>/dev/null || true
    fi
    kill_window_if_exists "$park_window"
    unset_window_option "$window" @editor-pane
    unset_window_option "$window" @park-session
    unset_window_option "$window" @park-window
    editor=""
  fi
  if [[ -n "$focus" && "$focus" != "$agent" ]]; then
    unset_window_option "$window" @focus-pane
  fi
  if [[ -n "$parked" && "$parked" != "$agent" ]]; then
    unset_window_option "$window" @parked-primary-pane
  fi

  session="$("$tmux_bin" display -p -t "$window" '#{session_name}' 2>/dev/null || true)"
  if is_workbench_helper_session "$session"; then
    unset_window_option "$window" @term-session
    unset_window_option "$window" @term-window
    return 0
  fi

  default_term_session="$(terminal_session_name "$session")"
  term_session="$(window_option "$window" @term-session)"
  if ! valid_terminal_session_name "$session" "$term_session"; then
    set_window_option "$window" @term-session "$default_term_session"
  fi

  term_window="$(window_option "$window" @term-window)"
  if [[ "$term_window" == "$window" ]] || ! is_paired_terminal_window_for "$term_window" "$window"; then
    unset_window_option "$window" @term-window
  fi
  sync_paired_window_name "$window"
}

safe_key() {
  local LC_ALL=C
  printf '%s' "${1//[!a-zA-Z0-9_.:-]/_}"
}

event_file_for_session() {
  printf '%s/%s.event\n' "$event_dir" "$(safe_key "$1")"
}

bump_event() {
  local session="${1:-}" file tmp

  [[ -n "$session" ]] || return 0
  ensure_event_dir
  file="$(event_file_for_session "$session")"
  tmp="$file.$$"
  printf '%s\t%s\n' "$(date +%s.%N)" "$$" > "$tmp" 2>/dev/null || return 0
  mv -f "$tmp" "$file" 2>/dev/null || true
}

bump_window_event() {
  local window="$1" session

  session="$("$tmux_bin" display -p -t "$window" '#{session_name}' 2>/dev/null || true)"
  bump_event "$session"
}

sanitize_name() {
  printf '%s' "$1" |
    tr '/:.[:space:]' '----' |
    tr -cs 'A-Za-z0-9_-' '-' |
    sed -E 's/^[-_]+//; s/[-_]+$//'
}

project_name() {
  local path="$1" rel base

  rel="${path#"$home_dir"/}"
  base="$(basename "$path")"

  case "$rel" in
    src/public/*) sanitize_name "public-$base" ;;
    src/private/*) sanitize_name "private-$base" ;;
    src/school/*) sanitize_name "school-$base" ;;
    src/dev/*) sanitize_name "dev-$base" ;;
    Research/*) sanitize_name "research-$base" ;;
    *) sanitize_name "$base" ;;
  esac
}

project_root_for_path() {
  local path="$1" root

  path="$(realpath -m "$path")"
  if command -v git >/dev/null 2>&1; then
    root="$(git -C "$path" rev-parse --show-toplevel 2>/dev/null || true)"
  fi

  printf '%s\n' "${root:-$path}"
}

unique_window_name() {
  local session="$1" base="$2" candidate n

  candidate="$base"
  n=2
  while "$tmux_bin" list-windows -t "$session" -F '#{window_name}' 2>/dev/null | grep -Fxq "$candidate"; do
    candidate="$base-$n"
    n=$((n + 1))
  done

  printf '%s\n' "$candidate"
}

find_window_by_root() {
  local session="$1" root="$2" name="$3"
  local id task_root window_name

  "$tmux_bin" list-windows -t "$session" -F '#{window_id}	#{@task-root}	#{window_name}' 2>/dev/null |
    while IFS=$'\t' read -r id task_root window_name; do
      if [[ "$task_root" == "$root" || "$window_name" == "$name" ]]; then
        printf '%s\n' "$id"
        return 0
      fi
    done
}

first_workbench_window() {
  local session="$1" window root agent

  while IFS=$'\t' read -r window root agent; do
    [[ -n "$window" && -n "$root" && -d "$root" && -n "$agent" ]] || continue
    printf '%s\n' "$window"
    return 0
  done < <("$tmux_bin" list-windows -t "$session" -F '#{window_id}	#{@task-root}	#{@agent-pane}' 2>/dev/null || true)
}

select_window() {
  local session="$1" window="$2"

  if [[ -n "${TMUX:-}" ]]; then
    "$tmux_bin" switch-client -t "$session" 2>/dev/null || true
    "$tmux_bin" select-window -t "$window" 2>/dev/null || true
  fi
}

capture_preview() {
  local pane="$1" window="$2" file tmp

  [[ -n "$pane" ]] || return 0
  pane_exists "$pane" || return 0

  ensure_preview_dir
  file="$preview_dir/$(safe_key "$window").txt"
  tmp="$file.tmp"

  "$tmux_bin" capture-pane -pJ -S -80 -t "$pane" > "$tmp" 2>/dev/null || true
  sed '/^[[:space:]]*$/d' "$tmp" | tail -n 24 > "$file" || true
  rm -f "$tmp"

  set_window_option "$window" @agent-preview-file "$file"
}

set_state() {
  local state="${1:-}" summary target window agent_pane updated owner
  shift || true
  summary="$*"
  summary="$(printf '%s' "$summary" | tr '\n' ' ' | cut -c 1-240)"

  [[ -n "$state" ]] || fail "usage: workbench.sh state STATE [summary]"
  # Event producers choose the state. Words in a summary (for example,
  # "fixed the failed test" or "blocked on your feedback") cannot override it.
  case "$state" in
    needs-input | needs-feedback | needs-help) state=waiting ;;
    error | failed | failure | canceled | cancelled | aborted | interrupted) state=blocked ;;
    busy) state=running ;;
  esac

  target="${TMUX_WORKBENCH_TARGET_PANE:-${TMUX_PANE:-}}"
  if [[ -n "$target" ]] && pane_exists "$target"; then
    owner="$(pane_option "$target" @workbench-window)"
    if [[ -n "$owner" ]]; then
      window="$owner"
    else
      window="$("$tmux_bin" display -p -t "$target" '#{window_id}')"
    fi
  else
    window="$(current_window)"
  fi

  agent_pane="$(window_option "$window" @agent-pane)"
  if [[ -z "$agent_pane" && -n "$target" ]] && pane_exists "$target"; then
    agent_pane="$target"
    set_window_option "$window" @agent-pane "$agent_pane"
    set_pane_option "$agent_pane" @pane-role agent
    set_pane_option "$agent_pane" @workbench-window "$window"
  fi

  updated="$(now_epoch)"
  set_agent_state_options "$window" "$state" "${summary:-$state}" "$updated"

  case "$state" in
    waiting | needs-input | blocked | error | done)
      capture_preview "$agent_pane" "$window"
      ;;
  esac

  bump_window_event "$window"
  "$tmux_bin" refresh-client -S 2>/dev/null || true
}

descendant_pids() {
  local pid="$1" child

  [[ -n "$pid" && -d "/proc/$pid" ]] || return 0
  printf '%s\n' "$pid"
  command -v pgrep >/dev/null 2>&1 || return 0

  while IFS= read -r child; do
    [[ -n "$child" ]] || continue
    descendant_pids "$child"
  done < <(pgrep -P "$pid" 2>/dev/null || true)
}

codex_session_for_pane() {
  local pane="$1" root_pid pid target best="" preferred

  root_pid="$("$tmux_bin" display -p -t "$pane" '#{pane_pid}' 2>/dev/null || true)"
  [[ -n "$root_pid" ]] || return 0
  preferred="$(window_option "$pane" @agent-session-file)"

  # One find per process lists its open transcripts (a readlink per fd was a
  # process each).
  while IFS= read -r pid; do
    [[ -n "$pid" ]] || continue
    while IFS= read -r target; do
      case "$target" in
        "${CODEX_HOME:-$HOME/.codex}"/sessions/*.jsonl)
          # A shared app-server can hold transcripts for several panes. Keep
          # this pane's known session instead of taking another pane's newest.
          if [[ "$target" == "$preferred" ]]; then
            printf '%s\n' "$target"
            return 0
          fi
          [[ -z "$best" || ! "$best" -nt "$target" ]] && best="$target"
          ;;
      esac
    done < <(find "/proc/$pid/fd" -mindepth 1 -maxdepth 1 -lname "${CODEX_HOME:-$HOME/.codex}/sessions/*.jsonl" -printf '%l\n' 2>/dev/null || true)
  done < <(descendant_pids "$root_pid")

  [[ -z "$best" ]] || printf '%s\n' "$best"
}

codex_state_from_session() {
  local file="$1" state="" summary="" updated="" line ts tail_lines

  [[ -n "$file" && -f "$file" ]] || return 0
  tail_lines="${WORKBENCH_CODEX_TAIL_LINES:-800}"
  [[ "$tail_lines" =~ ^[0-9]+$ && "$tail_lines" -gt 0 ]] || tail_lines=800

  while IFS= read -r line; do
    case "$line" in
      *'"type":"exec_approval_request"'* | *'"type":"apply_patch_approval_request"'*)
        state=waiting
        summary="needs approval"
        updated="$(now_epoch)"
        break
        ;;
      *'"type":"request_user_input"'* | *'"type":"elicitation_request"'* | *'"name":"request_user_input"'* | *'"name":"functions.request_user_input"'* | *'"name":"request_user_input_async"'* | *'"name":"functions.request_user_input_async"'* | *'"name":"request_permissions"'*)
        state=waiting
        summary="needs input"
        updated="$(now_epoch)"
        break
        ;;
      *'"type":"task_started"'*)
        state=running
        summary=working
        ts="$(printf '%s' "$line" | sed -n 's/.*"started_at":\([0-9][0-9]*\).*/\1/p')"
        [[ -n "$ts" ]] && updated="$ts"
        break
        ;;
      *'"type":"task_complete"'*)
        state=done
        summary=finished
        ts="$(printf '%s' "$line" | sed -n 's/.*"completed_at":\([0-9][0-9]*\).*/\1/p')"
        [[ -n "$ts" ]] && updated="$ts"
        break
        ;;
      *'"type":"turn_aborted"'* | *'"type":"task_aborted"'*)
        state=blocked
        summary=aborted
        updated="$(now_epoch)"
        break
        ;;
      *'"type":"error"'*)
        state=blocked
        summary=error
        updated="$(now_epoch)"
        break
        ;;
      *'"type":"agent_message"'* | *'"type":"reasoning"'* | *'"type":"function_call"'* | *'"type":"function_call_output"'* | *'"type":"response_item"'*)
        state=running
        summary=working
        updated="$(now_epoch)"
        break
        ;;
    esac
  done < <(
    if command -v tac >/dev/null 2>&1; then
      tail -n "$tail_lines" "$file" 2>/dev/null | tac 2>/dev/null || true
    else
      tail -n "$tail_lines" "$file" 2>/dev/null | sed '1!G;h;$!d' || true
    fi
  )

  [[ -n "$state" ]] || return 0
  printf '%s\t%s\t%s\n' "$state" "$summary" "${updated:-$(now_epoch)}"
}

# The last non-blank lines of a pane's capture (tmux capture-pane arguments
# after the count), into $capture, without sed and tail processes.
pane_tail() {
  local count="$1" line
  local -a lines=()
  shift
  capture=""
  while IFS= read -r line; do
    [[ "$line" =~ ^[[:space:]]*$ ]] || lines+=("$line")
  done < <("$tmux_bin" capture-pane "$@" 2>/dev/null || true)
  ((${#lines[@]})) || return 0
  ((${#lines[@]} > count)) && lines=("${lines[@]: -count}")
  printf -v capture '%s\n' "${lines[@]}"
  capture="${capture%$'\n'}"
}

# Whether any line of $2 matches the extended regex $1, as grep -E would.
any_line_matches() {
  local line
  while IFS= read -r line; do
    [[ "$line" =~ $1 ]] && return 0
  done <<<"$2"
  return 1
}

codex_state_from_pane() {
  local pane="$1" capture lowered footer updated

  [[ -n "$pane" ]] || return 0
  # Only inspect the visible UI. Tool output and scrollback often quote these
  # same phrases, so an unanchored match can keep a finished turn "running".
  pane_tail 32 -pJ -t "$pane"
  [[ -n "$capture" ]] || return 0

  updated="$EPOCHSECONDS"
  lowered="${capture,,}"
  # Browser/site permissions use a single-field MCP form: "enter to submit",
  # unlike multi-field questions' "submit answer/all". Match the live footer
  # (also when wrapped), ahead of any working indicator behind the dialog.
  # Restrict this to footer lines so quoted instructions and scrollback do not
  # keep the window orange after the user has answered.
  footer="$lowered"
  local -a footer_lines
  mapfile -t footer_lines <<<"$lowered"
  ((${#footer_lines[@]} > 6)) && printf -v footer '%s\n' "${footer_lines[@]: -6}" && footer="${footer%$'\n'}"
  if [[ "$footer" == *"esc to cancel"* ]] &&
    any_line_matches '^[[:space:]]*(enter to submit( (answer|all))?|press enter to confirm)([[:space:]]+(\||or)[[:space:]]|[[:space:]]*$)' "$footer"; then
    printf 'waiting\tneeds attention\t%s\n' "$updated"
    return
  fi
  if any_line_matches '^[[:space:]]*(› )?(approval requested:|needs your approval|do you want to approve|would you like to (run|apply))|^[[:space:]]*.*enter to submit (answer|all)' "$lowered"; then
    printf 'waiting\tneeds attention\t%s\n' "$updated"
  elif any_line_matches '^[[:space:]]*• .*esc to interrupt' "$lowered"; then
    printf 'running\tworking\t%s\n' "$updated"
  elif any_line_matches '^[[:space:]]*› ' "$lowered"; then
    printf 'idle\tready\t%s\n' "$updated"
  fi
}

claude_projects_dir() {
  printf '%s\n' "${CLAUDE_PROJECTS_DIR:-$home_dir/.claude/projects}"
}

# Claude Code appends to its transcript and closes it, so the fd scan used for
# codex finds nothing. Map pane -> cwd -> ~/.claude/projects/<cwd with / as ->
# instead, then take the newest transcript and confirm its cwd matches.
#
# Limitation: two Claude panes sharing one cwd resolve to the same transcript,
# so both windows report the newer one's state. The pane capture below still
# takes precedence for waiting/running, which is where it matters.
claude_session_for_pane() {
  local pane="$1" path slug dir file best="" best_mtime=0 mtime cwd

  path="$("$tmux_bin" display -p -t "$pane" '#{pane_current_path}' 2>/dev/null || true)"
  [[ -n "$path" ]] || return 0

  slug="${path//\//-}"
  dir="$(claude_projects_dir)/$slug"
  [[ -d "$dir" ]] || return 0

  # The newest (the last of equals), by test's -nt rather than a stat each.
  for file in "$dir"/*.jsonl; do
    [[ -f "$file" ]] || continue
    [[ -z "$best" || ! "$best" -nt "$file" ]] && best="$file"
  done
  [[ -n "$best" ]] || return 0

  # The first cwd only: sed stops there rather than reading the whole transcript.
  cwd="$(sed -n 's/.*"cwd":"\([^"]*\)".*/\1/p;T;q' "$best" 2>/dev/null || true)"
  [[ -z "$cwd" || "$cwd" == "$path" ]] || return 0

  printf '%s\n' "$best"
}

# Turn boundaries live in the transcript; approval prompts do not, so waiting is
# left to claude_state_from_pane.
claude_state_from_session() {
  local file="$1" state="" summary="" updated="" line ts tail_lines

  [[ -n "$file" && -f "$file" ]] || return 0
  tail_lines="${WORKBENCH_CLAUDE_TAIL_LINES:-400}"
  [[ "$tail_lines" =~ ^[0-9]+$ && "$tail_lines" -gt 0 ]] || tail_lines=400

  while IFS= read -r line; do
    case "$line" in
      *'"type":"assistant"'*)
        case "$line" in
          *'"stop_reason":"end_turn"'*)
            state=done
            summary=finished
            ;;
          *)
            state=running
            summary=working
            ;;
        esac
        ;;
      *'"type":"user"'*)
        state=running
        summary=working
        ;;
      *)
        continue
        ;;
    esac

    ts="$(printf '%s' "$line" | sed -n 's/.*"timestamp":"\([^"]*\)".*/\1/p')"
    if [[ -n "$ts" ]]; then
      updated="$(date -d "$ts" +%s 2>/dev/null || true)"
    fi
    break
  done < <(
    if command -v tac >/dev/null 2>&1; then
      tail -n "$tail_lines" "$file" 2>/dev/null | tac 2>/dev/null || true
    else
      tail -n "$tail_lines" "$file" 2>/dev/null | sed '1!G;h;$!d' || true
    fi
  )

  [[ -n "$state" ]] || return 0
  printf '%s\t%s\t%s\n' "$state" "$summary" "${updated:-$(now_epoch)}"
}

# Panes' current commands from the latest sync pass (agent_kind_for_pane),
# and each session's stamp file.
declare -A known_pane_command=() sync_stamp_file=() claude_tail_fd=() claude_interrupt_ts=()

# Whether a window's transcript changed since this was last asked for it: a
# marker file stamped before each read, so a write during the read still
# counts next time.
transcript_changed() {
  local marker="$sync_dir/window-${1#@}.seen"

  [[ -n "$2" && -f "$2" ]] || return 1
  [[ -e "$marker" && ! "$2" -nt "$marker" ]] && return 1
  : >"$marker" 2>/dev/null || true
  return 0
}

# Claude records an Esc interrupt in its transcript but fires no hook for it.
# It counts only when newer than the last hook event (`since`): a prompt or tool
# call after it fires a hook and clears it. The record shape, not the phrase,
# is matched, so tool output that merely quotes the phrase (escaped JSON) does
# not count.
claude_interrupted_since() {
  local file="$1" since="$2" fd line ts i key
  local -a lines

  [[ -n "$file" && -f "$file" && "$since" =~ ^[0-9]+$ ]] || return 1
  # The first look reads the transcript's end; later ones read only what was appended since, from
  # a descriptor held open across passes, with builtins. A tail | grep for every working agent
  # every second was nearly all of this loop's processes (27 a second, a quarter of a core).
  fd="${claude_tail_fd[$file]-}"
  if [[ -z "$fd" ]]; then
    if ((${#claude_tail_fd[@]} >= 48)); then
      for key in "${!claude_tail_fd[@]}"; do
        fd="${claude_tail_fd[$key]}"
        exec {fd}<&-
      done
      claude_tail_fd=() claude_interrupt_ts=()
    fi
    exec {fd}<"$file" 2>/dev/null || return 1
    claude_tail_fd[$file]="$fd"
    mapfile -t -u "$fd" lines
    line="$(tail -n "${WORKBENCH_CLAUDE_TAIL_LINES:-400}" "$file" 2>/dev/null |
      grep -F '"content":[{"type":"text","text":"[Request interrupted by user' || true)"
    line="${line##*$'\n'}"
  else
    mapfile -t -u "$fd" lines
    line=""
    for ((i = ${#lines[@]} - 1; i >= 0; i--)); do
      if [[ "${lines[i]}" == *'"content":[{"type":"text","text":"[Request interrupted by user'* ]]; then
        line="${lines[i]}"
        break
      fi
    done
  fi
  if [[ "$line" =~ \"timestamp\":\"([^\"]+)\" ]]; then
    ts="$(date -d "${BASH_REMATCH[1]}" +%s 2>/dev/null || true)"
    [[ "$ts" =~ ^[0-9]+$ ]] && claude_interrupt_ts[$file]="$ts"
  fi
  ts="${claude_interrupt_ts[$file]-}"
  [[ "$ts" =~ ^[0-9]+$ ]] && ((ts >= since))
}

# Markers verified against claude-code 2.1.x by capturing live panes: the
# working footer is the spinner verb with an elapsed readout ("✢ Orbiting… (27s
# · ↓ 1.4k tokens · thought for 7s)"); it does not always end in "tokens)".
#
# Idle is matched on the input prompt glyph, not on a footer hint: the hint text
# rotates ("? for shortcuts", "gh auth login for PR status", "<- for agents"),
# so no single hint is dependable. The prompt renders while working too, hence
# the ordering below - waiting, then running, then idle.
claude_state_from_pane() {
  local pane="$1" capture lowered updated

  [[ -n "$pane" ]] || return 0
  pane_tail 32 -pJ -S -40 -t "$pane"
  [[ -n "$capture" ]] || return 0

  updated="$EPOCHSECONDS"
  lowered="${capture,,}"
  case "$lowered" in
    *"do you want"* | *"don't ask again"* | *"no, and tell claude"*)
      printf 'waiting\tneeds approval\t%s\n' "$updated"
      ;;
    *"… ("* | *"tokens)"*)
      printf 'running\tworking\t%s\n' "$updated"
      ;;
    *"❯"* | *"? for shortcuts"*)
      printf 'idle\tready\t%s\n' "$updated"
      ;;
  esac
}

# A shell pane's agent kind, as "command|kind|when" per pane: working it out
# walks the pane's processes and reads transcripts, so status-loop keeps it
# for as long as transcripts are trusted (WORKBENCH_SESSION_RESCAN_SECS), or
# until the pane runs another command.
declare -A agent_kind_cache=()

cached_agent_kind() {
  local entry="${agent_kind_cache[$1]-}" kind

  [[ "$entry" == "$2|"* ]] || return 1
  ((EPOCHSECONDS - ${entry##*|} < ${WORKBENCH_SESSION_RESCAN_SECS:-30})) || return 1
  kind="${entry#*|}"
  printf '%s\n' "${kind%|*}"
}

# Fills agent_kind_cache in the calling shell; agent_kind_for_pane runs in
# command substitutions, whose assignments would be lost.
cache_agent_kind() {
  local pane="$1" command="${known_pane_command[$1]-}"

  case "$command" in
    claude | claude-raw | .claude-unwrapped | codex | codex-raw) return 0 ;;
  esac
  cached_agent_kind "$pane" "$command" >/dev/null && return 0
  agent_kind_cache[$pane]="$command|$(agent_kind_for_pane "$pane")|$EPOCHSECONDS"
}

agent_kind_for_pane() {
  local pane="$1" command

  if [[ -n "${known_pane_command[$pane]+set}" ]]; then
    command="${known_pane_command[$pane]}"
  else
    command="$("$tmux_bin" display -p -t "$pane" '#{pane_current_command}' 2>/dev/null || true)"
  fi
  case "$command" in
    claude | claude-raw | .claude-unwrapped) printf 'claude\n' ;;
    codex | codex-raw) printf 'codex\n' ;;
    *)
      cached_agent_kind "$pane" "$command" && return 0
      # Shelling out from the agent pane changes pane_current_command, so fall
      # back to transcript resolution. Codex is probed first: it holds an open
      # fd, which proves codex is live in this pane, whereas a Claude
      # transcript only proves Claude ran in this directory at some point.
      if [[ -n "$(codex_session_for_pane "$pane" || true)" ]]; then
        printf 'codex\n'
      elif [[ -n "$(claude_session_for_pane "$pane" || true)" ]]; then
        printf 'claude\n'
      else
        printf 'codex\n'
      fi
      ;;
  esac
}

agent_session_for_pane() {
  local pane="$1"

  case "$(agent_kind_for_pane "$pane")" in
    claude) claude_session_for_pane "$pane" ;;
    *) codex_session_for_pane "$pane" ;;
  esac
}

agent_state_from_session() {
  local file="$1"

  case "$file" in
    *"/.claude/projects/"*) claude_state_from_session "$file" ;;
    *) codex_state_from_session "$file" ;;
  esac
}

agent_state_from_pane() {
  local pane="$1"

  case "$(agent_kind_for_pane "$pane")" in
    claude) claude_state_from_pane "$pane" ;;
    *) codex_state_from_pane "$pane" ;;
  esac
}

sync_agent_states() {
  local session="${1:-}" stamp now last throttle window pane file state summary updated
  local current_state current_summary current_updated current_scan rescan_after needs_scan changed=0
  local file_sig current_sig pane_state pane_summary pane_updated hook_pid hook_command resume_grace scanned_file list

  [[ -n "$session" ]] || session="$(current_session 2>/dev/null || true)"
  [[ -n "$session" ]] || return 0

  # status-loop calls this every second: no subshells for what it always passes.
  throttle="${WORKBENCH_SYNC_INTERVAL_MS:-}"
  [[ "$throttle" =~ ^[1-9][0-9]*$ ]] || throttle="$(sync_interval_ms)"
  ensure_sync_dir
  stamp="${sync_stamp_file[$session]-}"
  if [[ -z "$stamp" ]]; then
    stamp="$sync_dir/$(safe_key "$session").stamp"
    sync_stamp_file[$session]="$stamp"
  fi
  now="${EPOCHREALTIME//[!0-9]/}"
  now="${now:0:${#now}-3}"
  last=0
  [[ -r "$stamp" ]] && { read -r last <"$stamp" || last=0; }
  resume_grace="${WORKBENCH_RESUME_GRACE_MS:-0}"
  if [[ "$last" =~ ^[0-9]+$ && "$last" -gt 0 && "$resume_grace" =~ ^[0-9]+$ && "$resume_grace" -gt 0 ]] &&
    ((now - last > 10000)); then
    # Status commands all become runnable together after suspend. Defer the
    # expensive process-tree/transcript scan until the desktop has settled.
    printf '%s\n' "$((now + resume_grace))" > "$stamp" 2>/dev/null || true
    return 0
  fi
  if [[ "$last" =~ ^[0-9]+$ ]] && ((now - last < throttle)); then
    return 0
  fi
  printf '%s\n' "$now" > "$stamp" 2>/dev/null || true

  # Every window's options and every pane's command in one tmux call (the
  # windows' lines start with @, the panes' with %), so a pass over windows
  # whose hooks own their state starts no other process.
  list="$("$tmux_bin" list-windows -t "$session" -F $'#{window_id}\037#{@agent-pane}\037#{@agent-state}\037#{@agent-summary}\037#{@agent-updated}\037#{@agent-session-file}\037#{@agent-session-scan}\037#{@agent-session-sig}\037#{@agent-hook-pid}' \; \
    list-panes -a -F $'#{pane_id}\037#{pane_current_command}' 2>/dev/null || true)"
  known_pane_command=()
  while IFS=$'\037' read -r pane hook_command; do
    [[ "$pane" == %* ]] && known_pane_command[$pane]="$hook_command"
  done <<<"$list"

  # A non-whitespace separator preserves empty options, including a missing
  # summary/session file; Bash's tab IFS would shift all the following fields.
  while IFS=$'\037' read -r window pane current_state current_summary current_updated file current_scan current_sig hook_pid; do
    [[ "$window" == @* && -n "$pane" ]] || continue
    [[ -n "${known_pane_command[$pane]+set}" ]] || continue

    # Both Codex and Claude use the lifecycle hook. Only Claude needs this
    # interrupt fallback; parsing Codex's prompt as Claude can incorrectly
    # mark a working Codex session idle. Codex transcripts also carry input
    # requests and aborts that its Stop/UserPromptSubmit hooks do not cover.
    if [[ -n "$hook_pid" ]]; then
      if [[ -d "/proc/$hook_pid" ]]; then
        hook_command=""
        read -r hook_command <"/proc/$hook_pid/comm" 2>/dev/null || true
        if [[ "$hook_command" == *codex* ]]; then
          # Discard an old Claude transcript cached before switching agents.
          [[ "$file" != *"/.claude/projects/"* ]] || file=""
        else
          # Hooks own Claude's state; only an interrupt needs detecting. The
          # screen cannot tell it apart from work: the input prompt is always
          # drawn and the spinner text varies. Its transcript is only read
          # again once it has changed.
          if [[ "$current_state" == running || "$current_state" == waiting ]] &&
            transcript_changed "$window" "$file" &&
            claude_interrupted_since "$file" "$current_updated"; then
            set_agent_state_options "$window" blocked interrupted "$(now_epoch)"
            changed=1
          fi
          continue
        fi
      else
        unset_window_option "$window" @agent-hook-pid
      fi
    fi

    cache_agent_kind "$pane"

    # A valid cached transcript is read every status update; rediscovering it
    # recursively walks pane descendants and every open fd, so do that much
    # less often. Lifecycle hooks and pane scraping still update state now.
    rescan_after="${WORKBENCH_SESSION_RESCAN_SECS:-30}"
    # A window whose search found no transcript searches again every 10 s, not every second:
    # two such windows (a Codex session, an idle one) were most of this loop's processes.
    [[ -n "$file" ]] || rescan_after="${WORKBENCH_SESSION_RESCAN_EMPTY_SECS:-10}"
    needs_scan=0
    if [[ -n "$file" && ! -f "$file" ]] || [[ ! "$current_scan" =~ ^[0-9]+$ ]]; then
      needs_scan=1
    elif ((now / 1000 - current_scan >= rescan_after)); then
      needs_scan=1
    fi
    if ((needs_scan)); then
      scanned_file="$(agent_session_for_pane "$pane" || true)"
      # Some Codex clients use an app-server outside the pane's process tree.
      # A failed fd lookup does not invalidate their cached transcript.
      [[ -z "$scanned_file" ]] || file="$scanned_file"
      [[ -f "$file" ]] || file=""
      set_window_option "$window" @agent-session-scan "$((now / 1000))"
    fi
    if [[ -z "$file" ]]; then
      state=""; summary=""; updated=""
      IFS=$'\t' read -r state summary updated < <(agent_state_from_pane "$pane") || true
      if [[ -n "$state" && "$state" != "$current_state" ]]; then
        # A bare prompt does not clear a completion, failure or input request,
        # only a stale "running".
        if [[ "$state" == waiting || "$state" == running || -z "$current_state" || "$state" == idle && "$current_state" == running ]]; then
          set_agent_state_options "$window" "$state" "$summary" "$updated"
          changed=1
        fi
      fi
      continue
    fi

    file_sig="$(stat -c '%Y:%s' "$file" 2>/dev/null || true)"
    if [[ -n "$file_sig" && "$file_sig" == "$current_sig" && -n "$current_state" && -n "$current_updated" ]]; then
      state=""; summary=""; updated=""
      IFS=$'\t' read -r state summary updated < <(agent_state_from_pane "$pane") || true
      if [[ -n "$state" && "$state" != "$current_state" ]] &&
        {
          [[ "$state" == waiting ]] ||
            [[ "$state" == running && "$current_state" =~ ^(done|idle|ready|blocked|error|waiting)$ ]] ||
            [[ "$state" == idle && "$current_state" =~ ^(running|waiting)$ ]]
        }; then
        set_agent_state_options "$window" "$state" "$summary" "$updated"
        changed=1
      fi
      continue
    fi

    state=""; summary=""; updated=""
    IFS=$'\t' read -r state summary updated < <(agent_state_from_session "$file") || true
    [[ -n "$state" ]] || continue
    pane_state=""; pane_summary=""; pane_updated=""
    IFS=$'\t' read -r pane_state pane_summary pane_updated < <(agent_state_from_pane "$pane") || true
    if [[ "$pane_state" == waiting ]] ||
      [[ "$pane_state" == running && "$state" =~ ^(done|idle|ready)$ ]]; then
      state="$pane_state"
      summary="$pane_summary"
      updated="$pane_updated"
    fi

    if [[ "$state" == "$current_state" && "$summary" == "$current_summary" && "$updated" == "$current_updated" && "$file_sig" == "$current_sig" ]]; then
      continue
    fi

    set_agent_state_options "$window" "$state" "$summary" "$updated"
    set_window_option "$window" @agent-session-file "$file"
    [[ -n "$file_sig" ]] && set_window_option "$window" @agent-session-sig "$file_sig"

    case "$state" in
      waiting | blocked | done)
        capture_preview "$pane" "$window"
        ;;
    esac
    changed=1
  done <<<"$list"

  if ((changed)); then
    bump_event "$session"
    "$tmux_bin" refresh-client -S 2>/dev/null || true
  fi
}

sync_all_agent_states() {
  local session

  "$tmux_bin" list-sessions -F '#{session_name}' 2>/dev/null |
    while IFS= read -r session; do
      [[ -n "$session" ]] || continue
      is_workbench_helper_session "$session" && continue
      sync_agent_states "$session" >/dev/null 2>&1 || true
    done
}

terminal_session_name() {
  local session="$1"

  printf '%s-terms\n' "$session"
}

workbench_session_for_context() {
  local session="$1" window="${2:-}" owner

  if is_workbench_helper_session "$session"; then
    if [[ -n "$window" ]]; then
      owner="$(window_option "$window" @workbench-session)"
      if [[ -n "$owner" && "$owner" != @* && "$owner" != "$session" ]]; then
        printf '%s\n' "$owner"
        return 0
      fi
    fi

    case "$session" in
      *-terms)
        while [[ "$session" == *-terms ]]; do
          session="${session%-terms}"
        done
        printf '%s\n' "$session"
        return 0
        ;;
    esac
  fi

  printf '%s\n' "$session"
}

set_roles_for_new_window() {
  local window="$1" agent="$2"

  set_pane_option "$agent" @pane-role agent

  set_pane_option "$agent" @workbench-window "$window"

  set_window_option "$window" @agent-pane "$agent"
  unset_window_option "$window" @editor-pane
  set_window_option "$window" @focus-pane "$agent"
  unset_window_option "$window" @parked-primary-pane
  unset_window_option "$window" @park-session
  unset_window_option "$window" @park-window
  set_window_option "$window" @primary agent
}

ensure_agent_pane() {
  local window="$1" agent pane root

  agent="$(window_option "$window" @agent-pane)"
  if [[ -n "$agent" ]] && pane_exists "$agent"; then
    heal_workbench_pane "$agent" "$window" agent
    printf '%s\n' "$agent"
    return 0
  fi

  root="$(window_task_root "$window" || true)"
  [[ -n "$root" ]] || return 1
  pane="$("$tmux_bin" list-panes -t "$window" -F '#{pane_id}' 2>/dev/null | head -n 1)"
  [[ -n "$pane" ]] || pane="$("$tmux_bin" split-window -d -c "$root" -t "$window" -P -F '#{pane_id}')"

  set_pane_option "$pane" @pane-role agent
  set_pane_option "$pane" @workbench-window "$window"
  set_window_option "$window" @agent-pane "$pane"
  set_window_option "$window" @focus-pane "$pane"
  set_window_option "$window" @primary agent
  unset_window_option "$window" @parked-primary-pane
  "$tmux_bin" send-keys -t "$pane" "$agent_cmd" Enter
  printf '%s\n' "$pane"
}

window_exists() {
  local window="$1" resolved

  [[ -n "$window" ]] || return 1
  resolved="$("$tmux_bin" display -p -t "$window" '#{window_id}' 2>/dev/null || true)"
  [[ -n "$resolved" && "$resolved" == "$window" ]]
}

window_index() {
  local window="$1"

  [[ -n "$window" ]] || return 1
  "$tmux_bin" display -p -t "$window" '#{window_index}' 2>/dev/null || true
}

window_at_index() {
  local session="$1" index="$2"

  [[ -n "$session" && -n "$index" ]] || return 1
  "$tmux_bin" list-windows -t "$session" -F '#{window_index}	#{window_id}' 2>/dev/null |
    awk -F '\t' -v wanted_index="$index" '$1 == wanted_index { print $2; exit }'
}

mark_paired_terminal_window() {
  local term_window="$1" workbench_session="$2" workbench_window="$3" root="$4" pane

  unset_window_option "$term_window" @task-name
  unset_window_option "$term_window" @task-root
  unset_window_option "$term_window" @agent-pane
  unset_window_option "$term_window" @editor-pane
  unset_window_option "$term_window" @focus-pane
  unset_window_option "$term_window" @parked-primary-pane
  unset_window_option "$term_window" @primary
  unset_window_option "$term_window" @park-session
  unset_window_option "$term_window" @park-window
  unset_window_option "$term_window" @parked-for
  unset_window_option "$term_window" @term-session
  unset_window_option "$term_window" @term-window
  unset_window_option "$term_window" @agent-state
  unset_window_option "$term_window" @agent-summary
  unset_window_option "$term_window" @agent-updated
  set_window_option "$term_window" @paired-terminal 1
  set_window_option "$term_window" @workbench-session "$workbench_session"
  set_window_option "$term_window" @workbench-window "$workbench_window"
  set_window_option "$term_window" @term-root "$root"
  sync_paired_terminal_state "$workbench_window" "$term_window"

  while IFS= read -r pane; do
    [[ -n "$pane" ]] || continue
    set_pane_option "$pane" @pane-role terminal
    set_pane_option "$pane" @workbench-window "$workbench_window"
  done < <("$tmux_bin" list-panes -t "$term_window" -F '#{pane_id}' 2>/dev/null || true)
}

find_paired_terminal_window() {
  local term_session="$1" workbench_window="$2" window paired paired_for

  while IFS=$'\t' read -r window paired paired_for; do
    [[ "$paired" == 1 && "$paired_for" == "$workbench_window" ]] || continue
    is_workbench_window "$window" && continue
    printf '%s\n' "$window"
    return 0
  done < <("$tmux_bin" list-windows -t "$term_session" -F '#{window_id}	#{@paired-terminal}	#{@workbench-window}' 2>/dev/null || true)
}

sync_terminal_window_index() {
  local workbench_window="$1" term_session="$2" term_window="$3"
  local target_index term_index occupant

  [[ -n "$workbench_window" && -n "$term_session" && -n "$term_window" ]] || return 0
  window_exists "$workbench_window" || return 0
  window_exists "$term_window" || return 0

  target_index="$(window_index "$workbench_window")"
  term_index="$(window_index "$term_window")"
  [[ -n "$target_index" && -n "$term_index" && "$target_index" != "$term_index" ]] || return 0

  occupant="$(window_at_index "$term_session" "$target_index")"
  if [[ -n "$occupant" && "$occupant" != "$term_window" ]]; then
    "$tmux_bin" swap-window -d -s "$term_window" -t "$occupant" 2>/dev/null || true
  else
    "$tmux_bin" move-window -d -s "$term_window" -t "$term_session:$target_index" 2>/dev/null || true
  fi
}

sync_paired_terminal_index() {
  local window="${1:-}" session root term_session term_window paired_for

  [[ -n "$window" ]] || window="$(current_window)"
  window_exists "$window" || return 0

  is_workbench_window "$window" || return 0
  heal_workbench_window "$window"
  root="$(window_task_root "$window")"

  session="$("$tmux_bin" display -p -t "$window" '#{session_name}' 2>/dev/null || true)"
  is_workbench_helper_session "$session" && return 0

  term_session="$(window_option "$window" @term-session)"
  if ! valid_terminal_session_name "$session" "$term_session"; then
    term_session="$(terminal_session_name "$session")"
    set_window_option "$window" @term-session "$term_session"
  fi
  term_window="$(window_option "$window" @term-window)"

  if ! is_paired_terminal_window_for "$term_window" "$window"; then
    unset_window_option "$window" @term-window
    term_window="$(ensure_paired_terminal_window "$window" || true)"
  fi
  [[ -n "$term_window" ]] || return 0

  paired_for="$(window_option "$term_window" @workbench-window)"
  [[ "$paired_for" == "$window" ]] || return 0
  sync_terminal_window_index "$window" "$term_session" "$term_window"
  sync_paired_terminal_state "$window" "$term_window"
}

sync_paired_terminal_indexes() {
  local session="${1:-}" window root

  [[ -n "$session" ]] || session="$(current_session 2>/dev/null || true)"
  [[ -n "$session" ]] || return 0
  is_workbench_helper_session "$session" && return 0

  "$tmux_bin" list-windows -t "$session" -F '#{window_id}	#{@task-root}' 2>/dev/null |
    while IFS=$'\t' read -r window root; do
      [[ -n "$window" && -n "$root" && -d "$root" ]] || continue
      sync_paired_terminal_index "$window" >/dev/null 2>&1 || true
    done
}

ensure_paired_terminal_window() {
  local window="$1" session name root term_session term_window existing paired_for

  session="$("$tmux_bin" display -p -t "$window" '#{session_name}' 2>/dev/null || true)"
  name="$(window_option "$window" @task-name)"
  root="$(window_task_root "$window" || true)"
  [[ -n "$session" && -n "$name" && -n "$root" ]] || return 1
  if is_workbench_helper_session "$session"; then
    unset_window_option "$window" @term-session
    unset_window_option "$window" @term-window
    return 1
  fi

  term_session="$(window_option "$window" @term-session)"
  if ! valid_terminal_session_name "$session" "$term_session"; then
    term_session="$(terminal_session_name "$session")"
    set_window_option "$window" @term-session "$term_session"
  fi

  term_window="$(window_option "$window" @term-window)"
  if is_paired_terminal_window_for "$term_window" "$window"; then
    mark_paired_terminal_window "$term_window" "$session" "$window" "$root"
    sync_terminal_window_index "$window" "$term_session" "$term_window"
    sync_paired_window_name "$window"
    printf '%s\n' "$term_window"
    return
  fi
  [[ -n "$term_window" ]] && set_window_option "$window" @term-window ""

  if "$tmux_bin" has-session -t "$term_session" 2>/dev/null; then
    existing="$(find_paired_terminal_window "$term_session" "$window")"
    if [[ -n "$existing" ]]; then
      mark_paired_terminal_window "$existing" "$session" "$window" "$root"
      set_window_option "$window" @term-session "$term_session"
      set_window_option "$window" @term-window "$existing"
      sync_terminal_window_index "$window" "$term_session" "$existing"
      sync_paired_window_name "$window"
      printf '%s\n' "$existing"
      return
    fi
    term_window="$("$tmux_bin" new-window -d -P -F '#{window_id}' -t "$term_session:" -n "$name" -c "$root")"
  else
    if ! term_window="$("$tmux_bin" new-session -d -P -F '#{window_id}' -s "$term_session" -n "$name" -c "$root" 2>/dev/null)"; then
      term_window="$("$tmux_bin" new-window -d -P -F '#{window_id}' -t "$term_session:" -n "$name" -c "$root")"
    fi
  fi

  mark_paired_terminal_window "$term_window" "$session" "$window" "$root"
  set_window_option "$window" @term-session "$term_session"
  set_window_option "$window" @term-window "$term_window"
  sync_terminal_window_index "$window" "$term_session" "$term_window"
  sync_paired_window_name "$window"
  printf '%s\n' "$term_window"
}

pane_matches_workbench_role() {
  local role="$1" command="$2" pane_role="${3:-}"

  case "$role" in
    agent)
      [[ "$command" == codex || "$command" == codex-raw || "$command" == claude || "$command" == claude-raw || "$pane_role" == agent ]]
      ;;
    *)
      return 1
      ;;
  esac
}

primary_workbench_pane_for_window() {
  local window="$1" pane command path role

  "$tmux_bin" list-panes -t "$window" -F '#{pane_id}	#{pane_current_command}	#{pane_current_path}	#{@pane-role}' 2>/dev/null |
    while IFS=$'\t' read -r pane command path role; do
      [[ -n "$pane" && -n "$path" && -d "$path" ]] || continue
      if pane_matches_workbench_role agent "$command" "$role"; then
        printf 'agent\t%s\t%s\n' "$pane" "$path"
        return 0
      fi
    done
}

find_terminal_window_for_workbench() {
  local session="$1" window="$2" term_session="$3"
  local index name candidate candidate_name

  "$tmux_bin" has-session -t "$term_session" 2>/dev/null || return 0

  candidate="$(find_paired_terminal_window "$term_session" "$window")"
  if [[ -n "$candidate" ]]; then
    printf '%s\n' "$candidate"
    return 0
  fi

  index="$(window_index "$window")"
  candidate="$(window_at_index "$term_session" "$index" || true)"
  if [[ -n "$candidate" ]]; then
    printf '%s\n' "$candidate"
    return 0
  fi

  name="$("$tmux_bin" display -p -t "$window" '#{window_name}' 2>/dev/null || true)"
  "$tmux_bin" list-windows -t "$term_session" -F '#{window_id}	#{window_name}' 2>/dev/null |
    while IFS=$'\t' read -r candidate candidate_name; do
      [[ -n "$candidate" && "$candidate_name" == "$name" ]] || continue
      printf '%s\n' "$candidate"
      return 0
    done
}

recover_restored_window() {
  local window="$1" session task_name primary_record primary_role primary_pane root
  local agent_pane term_session term_window

  window_exists "$window" || return 0
  session="$("$tmux_bin" display -p -t "$window" '#{session_name}' 2>/dev/null || true)"
  [[ -n "$session" ]] || return 0
  is_workbench_helper_session "$session" && return 0

  primary_record="$(primary_workbench_pane_for_window "$window" | head -n 1)"
  [[ -n "$primary_record" ]] || return 0
  IFS=$'\t' read -r primary_role primary_pane root <<<"$primary_record"
  [[ -n "$primary_role" && -n "$primary_pane" && -n "$root" && -d "$root" ]] || return 0

  task_name="$(window_option "$window" @task-name)"
  [[ -n "$task_name" ]] || task_name="$("$tmux_bin" display -p -t "$window" '#{window_name}' 2>/dev/null || true)"
  [[ -n "$task_name" ]] || task_name="$(project_name "$root")"

  set_window_option "$window" @task-name "$task_name"
  set_window_option "$window" @task-root "$root"
  set_window_option "$window" @focus-pane "$primary_pane"
  set_window_option "$window" @primary "$primary_role"
  [[ -n "$(window_option "$window" @agent-state)" ]] || set_window_option "$window" @agent-state idle
  [[ -n "$(window_option "$window" @agent-summary)" ]] || set_window_option "$window" @agent-summary ready
  [[ -n "$(window_option "$window" @agent-updated)" ]] || set_window_option "$window" @agent-updated "$(now_epoch)"

  unset_window_option "$window" @paired-terminal
  unset_window_option "$window" @workbench-session
  unset_window_option "$window" @workbench-window
  unset_window_option "$window" @term-root
  unset_window_option "$window" @parked-for

  [[ "$primary_role" == agent ]] || return 0
  agent_pane="$primary_pane"
  set_window_option "$window" @agent-pane "$agent_pane"
  unset_window_option "$window" @editor-pane
  unset_window_option "$window" @parked-primary-pane
  set_pane_option "$agent_pane" @pane-role agent
  set_pane_option "$agent_pane" @workbench-window "$window"

  term_session="$(terminal_session_name "$session")"
  set_window_option "$window" @term-session "$term_session"
  term_window="$(find_terminal_window_for_workbench "$session" "$window" "$term_session" | head -n 1)"
  if [[ -n "$term_window" && "$term_window" != "$window" ]]; then
    mark_paired_terminal_window "$term_window" "$session" "$window" "$root"
    set_window_option "$window" @term-window "$term_window"
    sync_terminal_window_index "$window" "$term_session" "$term_window"
    sync_paired_window_name "$window"
  else
    unset_window_option "$window" @term-window
  fi
}

recover_restored_workbench() {
  local window

  "$tmux_bin" list-windows -a -F '#{window_id}' 2>/dev/null |
    while IFS= read -r window; do
      [[ -n "$window" ]] || continue
      recover_restored_window "$window" >/dev/null 2>&1 || true
    done
}

heal_all_workbench_windows() {
  local window task_root parked_for

  "$tmux_bin" list-windows -a -F '#{window_id}	#{@task-root}	#{@parked-for}' 2>/dev/null |
    while IFS=$'\t' read -r window task_root parked_for; do
      [[ -n "$window" ]] || continue
      if [[ -n "$task_root" && -d "$task_root" ]]; then
        heal_workbench_window "$window" >/dev/null 2>&1 || true
      elif [[ -n "$parked_for" ]]; then
        set_workbench_window_options "$window"
      fi
    done
}

paired_terminal_spawn() {
  local window current root cwd new_pane

  window="$(current_window)"
  is_paired_terminal_window "$window" || return 1
  root="$(window_option "$window" @term-root)"
  mark_paired_terminal_window \
    "$window" \
    "$(window_option "$window" @workbench-session)" \
    "$(window_option "$window" @workbench-window)" \
    "$root"

  current="$(current_pane)"
  cwd="$(pane_cwd "$current" "${root:-$home_dir}")"
  new_pane="$("$tmux_bin" split-window -c "$cwd" -t "$current" -P -F '#{pane_id}')"
  set_pane_option "$new_pane" @pane-role terminal
  set_pane_option "$new_pane" @workbench-window "$(window_option "$window" @workbench-window)"
  "$tmux_bin" select-layout -t "$window" tiled >/dev/null 2>&1 || true
}

paired_terminal_close() {
  local window current count

  window="$(current_window)"
  is_paired_terminal_window "$window" || return 1

  count="$("$tmux_bin" list-panes -t "$window" 2>/dev/null | wc -l | tr -d ' ')"
  ((count > 1)) || return 0
  current="$(current_pane)"
  "$tmux_bin" kill-pane -t "$current" 2>/dev/null || return 0
  "$tmux_bin" select-layout -t "$window" tiled >/dev/null 2>&1 || true
}

paired_terminal_layout() {
  local window

  window="$(current_window)"
  is_paired_terminal_window "$window" || return 1
  "$tmux_bin" select-layout -t "$window" tiled >/dev/null 2>&1 || true
}

kill_windows_with_option() {
  local option="$1" value="$2" window opt_value

  [[ -n "$option" && -n "$value" ]] || return 0
  "$tmux_bin" list-windows -a -F '#{window_id}	#{'"$option"'}' 2>/dev/null |
    while IFS=$'\t' read -r window opt_value; do
      [[ -n "$window" && "$opt_value" == "$value" ]] || continue
      "$tmux_bin" kill-window -t "$window" 2>/dev/null || true
    done
}

kill_window_if_exists() {
  local window="$1"

  [[ -n "$window" ]] || return 0
  window_exists "$window" || return 0
  "$tmux_bin" kill-window -t "$window" 2>/dev/null || true
}

terminal_toggle() {
  local window

  window="$(current_window)"
  if is_workbench_window "$window"; then
    heal_workbench_window "$window"
    switch_to_paired_terminal "$window"
    return
  fi

  if is_paired_terminal_window "$window"; then
    paired_terminal_spawn
    return
  fi

  return 1
}

switch_to_paired_terminal() {
  local window="$1" term_window term_session

  is_workbench_window "$window" || return 0
  heal_workbench_window "$window"
  term_window="$(ensure_paired_terminal_window "$window")"
  [[ -n "$term_window" ]] || return 0
  sync_paired_window_name "$window"
  term_session="$(window_option "$window" @term-session)"
  "$tmux_bin" switch-client -t "$term_session" 2>/dev/null || true
  "$tmux_bin" select-window -t "$term_window" 2>/dev/null || true
}

show_terminal() {
  local window target term_session term_window

  window="$(current_window)"
  if is_workbench_window "$window"; then
    sync_paired_window_name "$window"
    target="$(fast_paired_terminal_target "$window" || true)"
    if [[ -n "$target" ]]; then
      IFS='|' read -r term_session term_window <<<"$target"
      fast_select_window "$term_session" "$term_window" && return 0
    fi
    switch_to_paired_terminal "$window"
    return 0
  fi

  is_paired_terminal_window "$window" && return 0
  return 0
}

fast_paired_terminal_target() {
  local window="$1" record session root term_session term_window term_record paired paired_for

  record="$("$tmux_bin" display -p -t "$window" '#{session_name}|#{@task-root}|#{@term-session}|#{@term-window}' 2>/dev/null || true)"
  IFS='|' read -r session root term_session term_window <<<"$record"
  [[ -n "$root" && -d "$root" && -n "$term_session" && -n "$term_window" ]] || return 1
  valid_terminal_session_name "$session" "$term_session" || return 1

  term_record="$("$tmux_bin" display -p -t "$term_window" '#{@paired-terminal}|#{@workbench-window}' 2>/dev/null || true)"
  IFS='|' read -r paired paired_for <<<"$term_record"
  [[ "$paired" == 1 && "$paired_for" == "$window" ]] || return 1

  printf '%s|%s\n' "$term_session" "$term_window"
}

fast_workbench_target() {
  local window="$1" record paired task_root workbench_session workbench_window workbench_root

  record="$("$tmux_bin" display -p -t "$window" '#{@paired-terminal}|#{@task-root}|#{@workbench-session}|#{@workbench-window}' 2>/dev/null || true)"
  IFS='|' read -r paired task_root workbench_session workbench_window <<<"$record"
  [[ "$paired" == 1 && -n "$workbench_session" && -n "$workbench_window" ]] || return 1
  [[ -z "$task_root" || ! -d "$task_root" ]] || return 1

  workbench_root="$("$tmux_bin" display -p -t "$workbench_window" '#{@task-root}' 2>/dev/null || true)"
  [[ -n "$workbench_root" && -d "$workbench_root" ]] || return 1

  printf '%s|%s\n' "$workbench_session" "$workbench_window"
}

fast_select_window() {
  local session="$1" window="$2"

  [[ -n "$session" && -n "$window" ]] || return 1
  "$tmux_bin" switch-client -t "$session" 2>/dev/null || return 1
  "$tmux_bin" select-window -t "$window" 2>/dev/null || return 1
}

fast_show_primary() {
  local window="$1" desired="${2:-}" record root agent
  local target target_role pane_record target_window pane_role owner
  local selected

  record="$("$tmux_bin" display -p -t "$window" '#{@task-root}|#{@agent-pane}' 2>/dev/null || true)"
  IFS='|' read -r root agent <<<"$record"
  [[ -n "$root" && -d "$root" ]] || return 1

  case "$desired" in
    agent | "")
      target="$agent"
      target_role=agent
      ;;
    *) return 1 ;;
  esac
  [[ -n "$target" ]] || return 1

  pane_record="$("$tmux_bin" display -p -t "$target" '#{window_id}|#{@pane-role}|#{@workbench-window}' 2>/dev/null || true)"
  IFS='|' read -r target_window pane_role owner <<<"$pane_record"
  [[ -n "$target_window" && "$pane_role" == "$target_role" && "$owner" == "$window" ]] || return 1

  [[ "$target_window" == "$window" ]] || return 1
  selected="$("$tmux_bin" display -p -t "$window" '#{pane_id}' 2>/dev/null || true)"
  [[ "$selected" == "$target" ]] || "$tmux_bin" select-pane -t "$target" 2>/dev/null || return 1

  set_window_option "$window" @focus-pane "$target"
  set_window_option "$window" @primary "$target_role"
}

select_primary() {
  local desired="${1:-agent}" window target workbench_session workbench_window

  case "$desired" in
    agent | "") desired=agent ;;
    *) return 0 ;;
  esac

  window="$(current_window)"
  if is_workbench_window "$window"; then
    fast_show_primary "$window" "$desired" || show_primary "$window" "$desired"
    return 0
  fi

  if is_paired_terminal_window "$window"; then
    sync_paired_window_name "$window"
    target="$(fast_workbench_target "$window" || true)"
    if [[ -z "$target" ]]; then
      workbench_window="$(window_option "$window" @workbench-window)"
      workbench_session="$(window_option "$window" @workbench-session)"
    else
      IFS='|' read -r workbench_session workbench_window <<<"$target"
    fi

    [[ -n "${workbench_window:-}" && -n "${workbench_session:-}" ]] || return 0
    fast_select_window "$workbench_session" "$workbench_window" || return 0
    fast_show_primary "$workbench_window" "$desired" || show_primary "$workbench_window" "$desired" || true
  fi
}

pair_toggle() {
  local window target term_session term_window workbench_window workbench_session

  window="$(current_window)"
  # Agent Hub opens agents as plain windows; adopt one the first time it is toggled.
  is_workbench_window "$window" || is_paired_terminal_window "$window" || recover_restored_window "$window"
  if is_workbench_window "$window"; then
    sync_paired_window_name "$window"
    target="$(fast_paired_terminal_target "$window" || true)"
    if [[ -n "$target" ]]; then
      IFS='|' read -r term_session term_window <<<"$target"
      fast_select_window "$term_session" "$term_window" && return 0
    fi
    switch_to_paired_terminal "$window"
    return 0
  fi

  if is_paired_terminal_window "$window"; then
    sync_paired_window_name "$window"
    target="$(fast_workbench_target "$window" || true)"
    if [[ -n "$target" ]]; then
      IFS='|' read -r workbench_session workbench_window <<<"$target"
      if fast_select_window "$workbench_session" "$workbench_window"; then
        fast_show_primary "$workbench_window" agent || show_primary "$workbench_window" agent || true
        return 0
      fi
    fi

    mark_paired_terminal_window \
      "$window" \
      "$(window_option "$window" @workbench-session)" \
      "$(window_option "$window" @workbench-window)" \
      "$(window_option "$window" @term-root)"
    workbench_window="$(window_option "$window" @workbench-window)"
    workbench_session="$(window_option "$window" @workbench-session)"
    [[ -n "$workbench_window" && -n "$workbench_session" ]] || return 0
    "$tmux_bin" switch-client -t "$workbench_session" 2>/dev/null || true
    "$tmux_bin" select-window -t "$workbench_window" 2>/dev/null || true
    show_primary "$workbench_window" agent || true
    return 0
  fi

  return 0
}

layout_window() {
  local window="${1:-}" agent

  [[ -n "$window" ]] || window="$(current_window)"
  is_workbench_window "$window" || return 0
  heal_workbench_window "$window"

  agent="$(window_option "$window" @agent-pane)"
  [[ -n "$agent" ]] || return 0
  if pane_in_window "$agent" "$window"; then
    "$tmux_bin" select-pane -t "$agent" 2>/dev/null || true
  fi
}

create_window() {
  local session="${1:-}" name="${2:-}" root="${3:-}" mode="${4:-reuse}"
  local existing window agent

  [[ -n "$session" && -n "$name" && -n "$root" ]] || fail "usage: workbench.sh create SESSION NAME ROOT"
  is_workbench_helper_session "$session" && fail "refusing to create workbench window in helper session: $session"
  root="$(realpath -m "$root")"
  [[ -d "$root" ]] || fail "not a directory: $root"

  if "$tmux_bin" has-session -t "$session" 2>/dev/null; then
    if [[ "$mode" == reuse ]]; then
      existing="$(find_window_by_root "$session" "$root" "$name" | head -n 1)"
      if [[ -n "$existing" ]]; then
        select_window "$session" "$existing"
        return 0
      fi
    fi
    window="$("$tmux_bin" new-window -d -P -F '#{window_id}' -t "$session:" -n "$name" -c "$root")"
  else
    window="$("$tmux_bin" new-session -d -P -F '#{window_id}' -s "$session" -n "$name" -c "$root")"
  fi
  set_workbench_window_options "$window"

  agent="$("$tmux_bin" list-panes -t "$window" -F '#{pane_id}' | head -n 1)"

  set_window_option "$window" @task-name "$name"
  set_window_option "$window" @task-root "$root"
  set_window_option "$window" @agent-state idle
  set_window_option "$window" @agent-summary "ready"
  set_window_option "$window" @agent-updated "$(now_epoch)"

  set_roles_for_new_window "$window" "$agent"
  ensure_paired_terminal_window "$window" >/dev/null

  "$tmux_bin" send-keys -t "$agent" "$agent_cmd" Enter
  layout_window "$window" || true
  bump_window_event "$window"
  "$tmux_bin" select-pane -t "$agent"
  select_window "$session" "$window"
}

new_current_window() {
  local pane window session cwd root name

  pane="$(current_pane)"
  window="$("$tmux_bin" display -p -t "$pane" '#{window_id}')"
  session="$("$tmux_bin" display -p -t "$pane" '#{session_name}')"
  session="$(workbench_session_for_context "$session" "$window")"
  cwd="$("$tmux_bin" display -p -t "$pane" '#{pane_current_path}')"
  root="$(project_root_for_path "$cwd")"
  name="$(unique_window_name "$session" "$(project_name "$root")")"

  create_window "$session" "$name" "$root" fresh
}

main_workspace() {
  local session="${1:-${TMUX_AGENT_MAIN_SESSION:-main}}" pane cwd root name window

  if "$tmux_bin" has-session -t "$session" 2>/dev/null; then
    window="$(first_workbench_window "$session")"
    if [[ -n "$window" ]]; then
      select_window "$session" "$window"
      show_primary "$window" agent || true
      return 0
    fi
  fi

  pane="$(current_pane 2>/dev/null || true)"
  if [[ -n "$pane" ]] && pane_exists "$pane"; then
    cwd="$("$tmux_bin" display -p -t "$pane" '#{pane_current_path}' 2>/dev/null || true)"
  fi
  cwd="${cwd:-$home_dir}"
  root="$(project_root_for_path "$cwd")"
  name="$(unique_window_name "$session" "$(project_name "$root")")"

  create_window "$session" "$name" "$root" reuse
}

toggle_primary() {
  local desired="${1:-}" window

  window="$(current_window)"
  fast_show_primary "$window" "$desired" || show_primary "$window" "$desired"
}

show_primary() {
  local window="$1" desired="${2:-}" root agent target target_role selected

  root="$(window_task_root "$window" || true)"
  [[ -n "$root" ]] || return 0
  heal_workbench_window "$window"

  case "$desired" in
    agent | "")
      agent="$(ensure_agent_pane "$window" || true)"
      [[ -n "$agent" ]] || return 0
      target="$agent"
      target_role=agent
      ;;
    *) return 0 ;;
  esac

  pane_in_window "$target" "$window" || return 0

  set_window_option "$window" @focus-pane "$target"
  set_window_option "$window" @primary "$target_role"
  selected="$("$tmux_bin" display -p -t "$window" '#{pane_id}' 2>/dev/null || true)"
  [[ "$selected" == "$target" ]] || "$tmux_bin" select-pane -t "$target" 2>/dev/null || true
}

handle_primary_pane_died() {
  local pane="${1:-}" role owner
  local focus parked park_window session

  [[ -n "$pane" ]] || return 0
  pane_exists "$pane" || return 0

  role="$(pane_option "$pane" @pane-role)"
  owner="$(pane_option "$pane" @workbench-window)"
  [[ "$role" == agent || "$role" == editor ]] || return 0

  [[ -n "$owner" ]] || return 0
  if ! window_exists "$owner"; then
    "$tmux_bin" kill-pane -t "$pane" 2>/dev/null || true
    return 0
  fi
  is_workbench_window "$owner" || return 0
  set_workbench_window_options "$owner"

  session="$("$tmux_bin" display -p -t "$owner" '#{session_name}' 2>/dev/null || true)"

  if [[ "$role" == editor ]]; then
    set_window_option "$owner" @editor-pane ""
  else
    set_window_option "$owner" @agent-pane ""
  fi

  focus="$(window_option "$owner" @focus-pane)"
  [[ "$focus" == "$pane" ]] && set_window_option "$owner" @focus-pane ""
  parked="$(window_option "$owner" @parked-primary-pane)"
  [[ "$parked" == "$pane" ]] && set_window_option "$owner" @parked-primary-pane ""

  "$tmux_bin" kill-pane -t "$pane" 2>/dev/null || true
  if [[ "$role" == editor ]]; then
    set_window_option "$owner" @editor-pane ""
  else
    set_window_option "$owner" @agent-pane ""
  fi

  park_window="$(window_option "$owner" @park-window)"
  if [[ -n "$park_window" ]] && ! window_exists "$park_window"; then
    unset_window_option "$owner" @park-window
    unset_window_option "$owner" @park-session
  fi

  sync_paired_terminal_index "$owner" >/dev/null 2>&1 || true
  [[ -n "$session" ]] && bump_event "$session"
  "$tmux_bin" refresh-client -S 2>/dev/null || true
}

close_window() {
  local window="${1:-}" session park_window parked_for term_window paired_for preview_file

  [[ -n "$window" ]] || window="$(current_window)"
  [[ -n "$window" ]] || return 0
  "$tmux_bin" display -p -t "$window" '#{window_id}' >/dev/null 2>&1 || return 0

  paired_for="$(window_option "$window" @workbench-window)"
  if is_paired_terminal_window "$window" && [[ -n "$paired_for" ]]; then
    if window_exists "$paired_for"; then
      window="$paired_for"
    else
      "$tmux_bin" kill-window -t "$window" 2>/dev/null || true
      return 0
    fi
  fi

  parked_for="$(window_option "$window" @parked-for)"
  if [[ -n "$parked_for" ]]; then
    window="$parked_for"
    "$tmux_bin" display -p -t "$window" '#{window_id}' >/dev/null 2>&1 || return 0
  fi

  session="$("$tmux_bin" display -p -t "$window" '#{session_name}' 2>/dev/null || true)"
  park_window="$(window_option "$window" @park-window)"
  term_window="$(window_option "$window" @term-window)"
  preview_file="$(window_option "$window" @agent-preview-file)"

  kill_windows_with_option '@parked-for' "$window"
  [[ "$park_window" == "$window" ]] || kill_window_if_exists "$park_window"

  kill_windows_with_option '@workbench-window' "$window"
  [[ "$term_window" == "$window" ]] || kill_window_if_exists "$term_window"
  [[ -n "$preview_file" && "$preview_file" == "$preview_dir"/* ]] && rm -f "$preview_file" 2>/dev/null || true

  "$tmux_bin" kill-window -t "$window" 2>/dev/null || true
  bump_event "$session"
  "$tmux_bin" refresh-client -S 2>/dev/null || true
}

cleanup_orphaned_paired_terminals() {
  local window paired workbench_window

  "$tmux_bin" list-windows -a -F '#{window_id}	#{@paired-terminal}	#{@workbench-window}' 2>/dev/null |
    while IFS=$'\t' read -r window paired workbench_window; do
      [[ "$paired" == 1 && -n "$workbench_window" ]] || continue
      window_exists "$workbench_window" && continue
      "$tmux_bin" kill-window -t "$window" 2>/dev/null || true
    done
}

cleanup_orphaned_parked_windows() {
  local window parked_for

  "$tmux_bin" list-windows -a -F '#{window_id}	#{@parked-for}' 2>/dev/null |
    while IFS=$'\t' read -r window parked_for; do
      [[ -n "$parked_for" ]] || continue
      window_exists "$parked_for" && continue
      "$tmux_bin" kill-window -t "$window" 2>/dev/null || true
    done
}

cleanup_orphans() {
  cleanup_orphaned_paired_terminals
  cleanup_orphaned_parked_windows
}

state_priority() {
  case "$1" in
    waiting | needs-input) printf '10' ;;
    blocked | error) printf '20' ;;
    done) printf '30' ;;
    running | busy) printf '40' ;;
    *) printf '90' ;;
  esac
}

next_agent() {
  local session current target

  session="$(current_session)"
  current="$(current_window)"

  target="$(
    "$tmux_bin" list-windows -t "$session" -F '#{window_id}	#{@agent-state}	#{@agent-pane}' |
      while IFS=$'\t' read -r window state pane; do
        [[ -n "$pane" ]] || continue
        state="${state:-idle}"
        case "$state" in
          waiting | needs-input | blocked | error | done)
            printf '%s\t%s\t%s\n' "$(state_priority "$state")" "$window" "$state"
            ;;
        esac
      done |
      sort -n |
      awk -F '\t' -v current="$current" '$2 != current { print $2; exit } END { }'
  )"

  if [[ -z "$target" ]]; then
    target="$(
      "$tmux_bin" list-windows -t "$session" -F '#{window_id}	#{@agent-state}	#{@agent-pane}' |
        while IFS=$'\t' read -r window state pane; do
          [[ -n "$pane" ]] || continue
          state="${state:-idle}"
          case "$state" in
            waiting | needs-input | blocked | error | done)
              printf '%s\t%s\n' "$(state_priority "$state")" "$window"
              ;;
          esac
        done |
        sort -n |
        awk -F '\t' 'NR == 1 { print $2 }'
    )"
  fi

  [[ -n "$target" ]] || return 0
  "$tmux_bin" select-window -t "$target"
  show_primary "$target" agent || true
}

summary() {
  local session waiting=0 blocked=0 done=0 running=0 state pane

  session="$("$tmux_bin" display -p '#{session_name}' 2>/dev/null || true)"
  [[ -n "$session" ]] || return 0
  sync_agent_states "$session" >/dev/null 2>&1 || true

  while IFS=$'\t' read -r state pane; do
    [[ -n "$pane" ]] || continue
    case "${state:-idle}" in
      waiting | needs-input) waiting=$((waiting + 1)) ;;
      blocked | error) blocked=$((blocked + 1)) ;;
      done) done=$((done + 1)) ;;
      running | busy) running=$((running + 1)) ;;
    esac
  done < <("$tmux_bin" list-windows -t "$session" -F '#{@agent-state}	#{@agent-pane}' 2>/dev/null || true)

  if ((waiting + blocked + done + running > 0)); then
    printf 'A:'
    printf '#[fg=#e6c27a]%sW ' "$waiting"
    printf '#[fg=#e38b96]%sB ' "$blocked"
    printf '#[fg=#a3c88b]%sD ' "$done"
    printf '#[fg=#8fd3e6]%sR' "$running"
  fi
}

status_sync() {
  local session workbench_session lock_file

  session="${TMUX_WORKBENCH_SESSION:-}"
  [[ -n "$session" ]] || session="$(current_session 2>/dev/null || true)"
  [[ -n "$session" ]] || return 0

  workbench_session="$session"
  while [[ "$workbench_session" == *-terms ]]; do
    workbench_session="${workbench_session%-terms}"
  done

  ensure_sync_dir
  lock_file="$sync_dir/$(safe_key "$workbench_session").lock"
  if command -v flock >/dev/null 2>&1; then
    (
      flock -n 9 || exit 0
      WORKBENCH_SYNC_INTERVAL_MS="${WORKBENCH_STATUS_SYNC_INTERVAL_MS:-1000}" \
        WORKBENCH_RESUME_GRACE_MS="${WORKBENCH_STATUS_RESUME_GRACE_MS:-5000}" \
        sync_agent_states "$workbench_session" >/dev/null 2>&1 || true
    ) 9>"$lock_file"
  else
    WORKBENCH_SYNC_INTERVAL_MS="${WORKBENCH_STATUS_SYNC_INTERVAL_MS:-1000}" \
      WORKBENCH_RESUME_GRACE_MS="${WORKBENCH_STATUS_RESUME_GRACE_MS:-5000}" \
      sync_agent_states "$workbench_session" >/dev/null 2>&1 || true
  fi
}

# status_sync for every session someone is looking at, once a second, from one
# long-lived process (tmux-workbench-sync.service). As a status-right #() job
# it was a new bash reading this file on every bar redraw, about once a
# second per client, and a full pass started some 80 processes.
status_loop() {
  local interval="${WORKBENCH_STATUS_LOOP_SECS:-1}" sleep_fd sessions session seen

  # A forkless sleep: read times out on a pipe nobody writes to.
  exec {sleep_fd}<> <(:)
  while :; do
    if sessions="$("$tmux_bin" list-clients -F '#{client_session}' 2>/dev/null)"; then
      seen=" "
      while IFS= read -r session; do
        while [[ "$session" == *-terms ]]; do
          session="${session%-terms}"
        done
        [[ -n "$session" && "$seen" != *" $session "* ]] || continue
        seen+="$session "
        # Just under the loop's period, so no pass is skipped as too soon.
        WORKBENCH_SYNC_INTERVAL_MS="${WORKBENCH_STATUS_SYNC_INTERVAL_MS:-$((interval * 1000 - 100))}" \
          WORKBENCH_RESUME_GRACE_MS="${WORKBENCH_STATUS_RESUME_GRACE_MS:-5000}" \
          sync_agent_states "$session" >/dev/null 2>&1 || true
      done <<<"$sessions"
    fi
    read -rt "$interval" -u "$sleep_fd" _ || true
  done
}

cmd="${1:-}"
shift || true

case "$cmd" in
  create)
    create_window "$@"
    ;;
  new)
    new_current_window
    ;;
  main)
    main_workspace "${1:-}"
    ;;
  layout)
    layout_window "${1:-}"
    ;;
  primary | show-primary)
    select_primary "${1:-agent}"
    ;;
  toggle-primary)
    toggle_primary "${1:-}"
    ;;
  terminal | show-terminal)
    show_terminal
    ;;
  terminal-toggle)
    terminal_toggle
    ;;
  pair-toggle)
    pair_toggle
    ;;
  terminal-close)
    paired_terminal_close
    ;;
  terminal-layout)
    paired_terminal_layout
    ;;
  sync-paired-terminal-index)
    sync_paired_terminal_index "${1:-}"
    ;;
  sync-paired-terminals)
    sync_paired_terminal_indexes "${1:-}"
    ;;
  close-window)
    close_window "${1:-}"
    ;;
  pane-died)
    handle_primary_pane_died "${1:-}"
    ;;
  cleanup)
    cleanup_orphans
    ;;
  next-agent)
    next_agent
    ;;
  sync)
    sync_agent_states "${1:-}"
    ;;
  sync-all)
    sync_all_agent_states
    ;;
  event)
    bump_event "${1:-$(current_session 2>/dev/null || true)}"
    "$tmux_bin" refresh-client -S 2>/dev/null || true
    ;;
  window-renamed)
    sync_paired_window_name "${1:-}" event "${2:-}"
    [[ -z "${1:-}" ]] || bump_window_event "$1"
    "$tmux_bin" refresh-client -S 2>/dev/null || true
    ;;
  state)
    set_state "$@"
    ;;
  summary)
    summary
    ;;
  status-sync)
    status_sync
    ;;
  status-loop)
    status_loop
    ;;
  recover-restored)
    recover_restored_workbench
    ;;
  heal-all)
    heal_all_workbench_windows
    ;;
  *)
    cat >&2 <<'EOF'
usage: workbench.sh COMMAND

commands:
  create SESSION NAME ROOT
  new
  main [SESSION]
  layout [WINDOW]
  primary [agent]
  terminal
  toggle-primary [agent]
  terminal-toggle
  pair-toggle
  terminal-close
  terminal-layout
  sync-paired-terminal-index [WINDOW]
  sync-paired-terminals [SESSION]
  close-window [WINDOW]
  pane-died PANE
  cleanup
  next-agent
  sync [SESSION]
  sync-all
  event [SESSION]
  window-renamed WINDOW NAME
  state STATE [summary]
  summary
  status-sync
  status-loop
  recover-restored
  heal-all
EOF
    exit 2
    ;;
esac
