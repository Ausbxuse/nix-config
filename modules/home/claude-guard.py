#!/usr/bin/env python3
"""PreToolUse guard: the standing rules, enforced instead of remembered.

Exit 2 blocks the call and shows the reason to the agent. Registered for Bash,
Edit and Write in ~/.claude/settings.json (modules/home/claude.nix).
"""
import json
import os
import re
import sys

ev = json.load(sys.stdin)
tool, inp = ev.get("tool_name", ""), ev.get("tool_input", {}) or {}
cwd = ev.get("cwd", "") or os.getcwd()


def block(why):
    print(f"guard: {why}", file=sys.stderr)
    sys.exit(2)


if tool == "Bash":
    # heredoc bodies and quoted prose are data, not commands
    c = re.sub(r"<<-?\s*['\"]?(\w+)['\"]?\n.*?\n\1\b", "<<doc", inp.get("command", ""), flags=re.S)
    at = r"(?:^|[;&|(`]|\$\(|\bssh\s+\S+\s+['\"]?)\s*(?:sudo\s+)?"  # a command's start
    if re.search(at + r"pkill\s+(-\w+\s+)*-\w*f", c, re.M) or re.search(at + r"killall\b", c, re.M):
        block("kill by PID (look it up first); never pkill -f / killall, the pattern matches your own shell")
    if "8765" in c and re.search(r"\b(kill|fuser\s+-k|xargs\s+kill)\b", c):
        block("port 8765 is the real agent-hub; never kill it")
    if re.search(r"systemctl\s+--user\s+(stop|restart|kill)\s+agent-hub\b", c):
        block("the running agent-hub is his; don't stop or restart it")
    nixcfg = "nix-config" in cwd or "nix-config" in c
    if nixcfg and re.search(r"\bgit\b[^;&|]*\b(stash|reset\s+--hard|clean\s+-\w*f|checkout\s+--\s+\.|restore\s+\.)", c):
        block("nix-config has a dirty tree: no stash/reset/clean; compare via file copies or a scratch worktree")
    main = cwd.rstrip("/") == "/home/zhenyu/src/public/valerie" or re.search(r"cd\s+(~|/home/zhenyu)/src/public/valerie(\s|&|;|$)", c)
    if main and re.search(r"\bgit\s+(checkout|switch)\s+(-q\s+)?(-[bcB]\s+|-qb\s+)?(agent|task|batch)/", c):
        block("valerie's main checkout stays on master (merge-ship needs it): work in a worktree, git worktree add ../valerie-wt/NAME -b agent/NAME master")
    if re.search(at + r"tmux\b[^;&|]*\bkill-server\b", c, re.M):
        block("no tmux kill-server: 2026-12-07 killing a duplicate server set off a stale unit's ExecStop that killed his main server; ask him to do it")
    if re.search(at + r"tmux\s+display-message(?![^;&|]*\s-p\b)", c, re.M):
        block("no tmux display-message; surface attention through the status bar")
    if re.search(r"__NV_PRIME_RENDER_OFFLOAD=1|__GLX_VENDOR_LIBRARY_NAME=nvidia|__EGL_VENDOR_LIBRARY_FILENAMES=[^ ]*nvidia", c):
        block("keep the NVIDIA dGPU asleep: headless and test runs use the Intel iGPU only")
    if re.search(r"\bread\b[^;&|]*<\s*/dev/zero", c):
        block("read < /dev/zero never waits (no newline): it spins a core. Wait with timeout N tail -f /dev/null or the Monitor tool")
    if re.search(at + r"(?:cp|install|mv|ln)\b[^;&|]*\s(?:~|\$HOME|/home/zhenyu)/\.claude/(?:hooks/|settings\.json)", c, re.M):
        block("~/.claude/hooks and settings.json are Home Manager's: a plain file there breaks `just sys` (would be clobbered); edit nix-config and let `just sys` install it")
    if re.search(r"prime\.sync|prime-select\s+nvidia", c):
        block("razy stays on PRIME offload")
    # 2026-12-10 an agent's local milkyway build held razy at 16 W on battery; timy is the builder
    try:
        unplugged = open("/sys/class/power_supply/BAT0/status").read().strip() == "Discharging"
    except OSError:
        unplugged = False
    if unplugged:
        m = re.search(at + r"(?:nix\s+(?:build|flake\s+check)|nix-build|nixos-rebuild\s+(?:build|switch|test|boot))\b[^;&|]*", c, re.M)
        if m and not re.search(r"\bssh\b", c[:m.end()]) and not re.search(r"(?:--max-jobs|-j)\s*0\b|--build-host|--store\s+ssh", m.group(0)):
            block("razy is on battery: build on timy, add --max-jobs 0 (timy is the remote builder), --build-host timy, or run it over ssh timy")
        m = re.search(at + r"(?:cargo\s+(?:\+\S+\s+)?(?:build|test|check|clippy|run|bench|nextest|doc)|go\s+(?:build|test|install))\b", c, re.M)
        if m and not re.search(r"\bssh\b", c[:m.end()]):
            block("razy is on battery: compile on timy (ssh timy, or the repo's remote check script), not locally")

if tool in ("Edit", "Write", "MultiEdit"):
    path = inp.get("file_path", "")
    if path.endswith("ledger/feedback.md"):
        new = inp.get("new_string", "") + inp.get("content", "")
        old = inp.get("old_string", "")
        for e in inp.get("edits", []) or []:
            new += e.get("new_string", "")
            old += e.get("old_string", "")
        if new.count("- [x]") > old.count("- [x]"):
            block("tick ledger items with `scripts/ledger done PATTERN iter-N` (it checks the iter shipped)")
