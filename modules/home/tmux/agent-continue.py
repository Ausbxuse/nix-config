# agent-continue: after tmux-resurrect restores the agents (each pane resumed as
# `claude --resume <id>` / `codex resume <id>`), type `continue` into every agent
# whose last turn was cut off by the shutdown, once its input box is ready.
#
# Interrupted (from the transcript, ignoring sidechains and meta entries):
#   claude: the last message is the user's prompt or a tool_result with no
#           reply, or an assistant tool_use/thinking with no tool_result.
#           "[Request interrupted by user...]" means he stopped it: skip.
#   codex:  the last task_started has no task_complete/turn_aborted after it
#           (turn_aborted is Esc: skip).
# A marker per session id (~/.local/state/agent-continue/<id>) holds the last
# entry already continued, so a later restore never re-sends for it.
#
# Busy agents are never sent to, whenever this runs: the local agent-hub
# (GET $AGENT_CONTINUE_HUB/api/state, 3 s timeout) is asked for each pane's
# state, and running/waiting/blocked/active panes are skipped until the timeout.
# If the hub is unreachable the pane alone decides: "esc to interrupt" or a
# spinner line (✶✻✽✢·* ... …) means busy; otherwise an empty input box is ready.
#
# Usage: agent-continue [--timeout SECONDS] [-n|--dry-run]
# Env: AGENT_CONTINUE_TMUX (default "tmux"), CLAUDE_CONFIG_DIR, CODEX_HOME,
#      AGENT_CONTINUE_STATE, AGENT_CONTINUE_HUB (default http://127.0.0.1:8765).
import glob
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import time
import urllib.request

UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
CLAUDE_RE = re.compile(r"(?:^|[/ ])claude\S*\s(?:.*\s)?--resume[ =](" + UUID + ")")
CODEX_RE = re.compile(r"(?:^|[/ ])codex\S*\s(?:.*\s)?resume\s(" + UUID + ")")
TMUX = shlex.split(os.environ.get("AGENT_CONTINUE_TMUX", "tmux"))
CLAUDE_HOME = os.environ.get("CLAUDE_CONFIG_DIR", os.path.expanduser("~/.claude"))
CODEX_HOME = os.environ.get("CODEX_HOME", os.path.expanduser("~/.codex"))
HUB = os.environ.get("AGENT_CONTINUE_HUB", "http://127.0.0.1:8765").rstrip("/")
BUSY_STATES = {"running", "waiting", "blocked", "active"}
SPINNER_RE = re.compile(r"^\s*[✶✻✽✢·*]\s.*…")
STATE = os.environ.get(
    "AGENT_CONTINUE_STATE",
    os.path.join(os.environ.get("XDG_STATE_HOME", os.path.expanduser("~/.local/state")), "agent-continue"),
)


def log(msg):
    print(f"agent-continue: {msg}", flush=True)


def _lines(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                yield json.loads(line)
            except ValueError:
                continue


def _content(entry):
    c = (entry.get("message") or {}).get("content")
    if isinstance(c, str):
        return [{"type": "text", "text": c}]
    return c if isinstance(c, list) else []


def claude_state(path):
    """('interrupted'|'finished'|'user-interrupted', key of the last entry)."""
    last = None
    for e in _lines(path):
        if e.get("type") not in ("user", "assistant") or e.get("isSidechain") or e.get("isMeta"):
            continue
        if e.get("isCompactSummary"):
            continue
        last = e
    if last is None:
        return "finished", ""
    key = last.get("uuid", "")
    blocks = _content(last)
    kinds = {b.get("type") for b in blocks if isinstance(b, dict)}
    text = "".join(b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text").strip()
    if last["type"] == "assistant":
        if "tool_use" in kinds or not text:
            return "interrupted", key
        return "finished", key
    if text.startswith("[Request interrupted by user"):
        return "user-interrupted", key
    if "tool_result" in kinds:
        return "interrupted", key
    if text.startswith(("<command-name>", "<local-command-", "<bash-")):
        return "finished", key  # a slash command or ! shell, not a turn
    return ("interrupted", key) if text else ("finished", key)


def codex_state(path):
    state, key = "finished", ""
    for i, e in enumerate(_lines(path)):
        p = e.get("payload") or {}
        if e.get("type") != "event_msg":
            continue
        t = p.get("type")
        if t == "task_started":
            state, key = "interrupted", p.get("turn_id") or e.get("timestamp") or str(i)
        elif t == "task_complete":
            state = "finished"
        elif t == "turn_aborted":
            state = "user-interrupted" if p.get("reason", "interrupted") == "interrupted" else "interrupted"
    return state, key


def transcript(kind, sid):
    if kind == "claude":
        hits = glob.glob(os.path.join(CLAUDE_HOME, "projects", "*", sid + ".jsonl"))
    else:
        hits = glob.glob(os.path.join(CODEX_HOME, "sessions", "**", f"rollout-*{sid}.jsonl"), recursive=True)
    return max(hits, key=os.path.getmtime) if hits else None


def decide(kind, path):
    return (claude_state if kind == "claude" else codex_state)(path)


def tmux(*args):
    return subprocess.run(TMUX + list(args), capture_output=True, text=True).stdout


def descendants(pid):
    out, todo = [], [pid]
    while todo:
        p = todo.pop()
        out.append(p)
        for task in glob.glob(f"/proc/{p}/task/*/children"):
            try:
                todo += open(task).read().split()
            except OSError:
                pass
    return out


def pane_agent(pane_pid, start_cmd):
    """(kind, id) of the resumed agent running in a pane, from its argv."""
    cmds = [start_cmd]
    for p in descendants(pane_pid):
        try:
            cmds.append(open(f"/proc/{p}/cmdline", "rb").read().replace(b"\0", b" ").decode(errors="replace"))
        except OSError:
            pass
    for c in cmds:
        for kind, rx in (("claude", CLAUDE_RE), ("codex", CODEX_RE)):
            m = rx.search(c)
            if m:
                return kind, m.group(1)
    return None


def hub_busy():
    """Set of local pane ids the agent-hub reports as busy, or None if the hub is unreachable."""
    try:
        with urllib.request.urlopen(HUB + "/api/state", timeout=3) as r:
            agents = json.load(r).get("agents") or []
    except (OSError, ValueError, AttributeError):
        return None
    host = socket.gethostname()
    return {a.get("pane") for a in agents if isinstance(a, dict)
            and a.get("connection_id") in (host, "", None) and a.get("state") in BUSY_STATES}


def ready(pane, kind):
    """The agent's input box is drawn and empty, and nothing on screen says it is working."""
    screen = tmux("capture-pane", "-p", "-t", pane).rstrip().splitlines()[-15:]
    if any("esc to interrupt" in line or SPINNER_RE.match(line) for line in screen):
        return False
    if kind == "claude":
        return any(re.match(r"^\s*(?:│\s*)?[❯>]\s*(?:│\s*)?$", line) for line in screen)
    return any(re.match(r"^\s*[›▌]", line) for line in screen)


def marker(sid):
    return os.path.join(STATE, sid)


def main(argv):
    timeout, dry = 60.0, False
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("-n", "--dry-run"):
            dry = True
        elif a == "--timeout":
            i += 1
            timeout = float(argv[i])
        else:
            print(__doc__ or "usage: agent-continue [--timeout S] [-n]", file=sys.stderr)
            return 2
        i += 1
    os.makedirs(STATE, exist_ok=True)
    deadline = time.monotonic() + timeout
    seen, pending = set(), {}
    while True:
        for line in tmux("list-panes", "-a", "-F", "#{pane_id}\t#{pane_pid}\t#{pane_start_command}").splitlines():
            pane, pid, start = (line.split("\t", 2) + ["", ""])[:3]
            if pane in seen or not pid.isdigit():
                continue
            agent = pane_agent(pid, start)
            if not agent:
                continue
            seen.add(pane)
            kind, sid = agent
            path = transcript(kind, sid)
            if not path:
                log(f"{pane} {kind} {sid}: no transcript, skip")
                continue
            state, key = decide(kind, path)
            done = open(marker(sid)).read().strip() if os.path.exists(marker(sid)) else None
            if state != "interrupted":
                log(f"{pane} {kind} {sid}: {state}, skip")
            elif done == key:
                log(f"{pane} {kind} {sid}: interrupted, already continued ({key}), skip")
            else:
                log(f"{pane} {kind} {sid}: interrupted, waiting for its input box")
                pending[pane] = (kind, sid, key)
        busy = hub_busy() if pending else set()
        for pane, (kind, sid, key) in list(pending.items()):
            if busy and pane in busy:
                continue  # the hub says it is working: never type into it
            if not ready(pane, kind):
                continue
            del pending[pane]
            if dry:
                log(f"{pane} {kind} {sid}: would send continue")
                continue
            # Write the marker first: a crash after it costs one continue, never two.
            with open(marker(sid), "w") as f:
                f.write(key + "\n")
            tmux("send-keys", "-t", pane, "-l", "continue")
            tmux("send-keys", "-t", pane, "Enter")
            log(f"{pane} {kind} {sid}: sent continue")
        if time.monotonic() >= deadline:
            break
        if seen and not pending and time.monotonic() >= deadline - timeout + 15:
            break  # every agent found is handled; restores land within seconds
        time.sleep(1)
    for pane, (kind, sid, _) in pending.items():
        log(f"{pane} {kind} {sid}: busy or input box never appeared, gave up")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
