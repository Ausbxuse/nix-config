#!/usr/bin/env bash
# Status-bar origin label for one tmux client. SSH_CONNECTION in the session
# environment only records the most recent attach, so a local client would show
# user@host after anyone attached over SSH; ask the client process instead.
# A status job, rerun every second: builtins only.
{
  while IFS= read -r -d '' kv; do
    if [[ "$kv" == SSH_CONNECTION=* ]]; then
      printf '%s@%s ' "$USER" "${HOSTNAME%%.*}"
      exit 0
    fi
  done <"/proc/${1:-0}/environ"
} 2>/dev/null
printf 'local '
