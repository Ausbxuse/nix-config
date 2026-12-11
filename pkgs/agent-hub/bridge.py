"""Small tmux adapter. All targets are qualified by a connection and pane PID."""

import functools
import hashlib
import os
import re
import shlex
import subprocess
import threading
import time
import uuid
from pathlib import Path

from live import steady

SEP = "\x1f"
FIELDS = {
    "session": "session_name", "window": "window_id", "window_name": "window_name",
    "session_id": "session_id", "window_index": "window_index", "pane_index": "pane_index",
    "pane": "pane_id", "pid": "pane_pid", "command": "pane_current_command",
    "cwd": "pane_current_path", "role": "@pane-role", "owner": "@workbench-window",
    "primary": "@agent-pane", "state": "@agent-state", "summary": "@agent-summary",
    "updated": "@agent-updated", "hook_pid": "@agent-hook-pid", "dead": "pane_dead",
    "cursor_x": "cursor_x", "cursor_y": "cursor_y", "in_mode": "pane_in_mode",
}
FORMAT = SEP.join("#{" + value + "}" for value in FIELDS.values())
RUNTIMES = ("codex", "claude", "hermes", "opencode", "aider")
# The tmux session new agents open in, each as a window of it.
AGENT_SESSION = "main"
# Match the CLI error marker and reason, independently of the suggested next
# step. Narrow panes can wrap any space in the sentence, including before 'at'.
CAPACITY = re.compile(
    r"^(?:■|⚠\ufe0f?)[ \t]+(?:(?:Selected|The)\s+)?model\s+is\s+(?:currently\s+)?at\s+capacity"
    r"(?:\.|(?=[ \t]*$))", re.M | re.I)
COMPACTION_STATUS = re.compile(
    r"^\s*[•●✻✽✶✢✳·*]\s+(?:Auto[- ]?)?Compacting(?:\s+(?:context|conversation))?\s*(?:…|\.{3})?"
    r"(?:\s*\((?:\d+[hms]\s*)+(?:[•·][^)\n]*)?\))?"
    r"(?:\s*·\s*\d+ background terminals? running(?:\s*·[^\n]*)?)?\s*$", re.I)
CODEX_PLACEHOLDERS = {"Ask Codex to do anything", "Find and fix a bug in @filename",
                      "Improve documentation in @filename", "Write tests for @filename",
                      "Summarize recent commits", "Explain this codebase", "Implement {feature}",
                      "Run /review on my current changes", "Use /skills to list available skills"}
QUOTA_NOTICE = re.compile(
    r"^⚠\ufe0f?\s+Heads up, you have (?:less than )?<?\d+(?:\.\d+)?% of your "
    r"(?:weekly|daily|session|5h|5-hour) limit left\.(?: Run /status for a breakdown\.)?$", re.I)
QUOTA_FOOTER = re.compile(
    r"^⚠\ufe0f?\s+(?:weekly|daily|session|5h|5-hour) limit: only <?\d+(?:\.\d+)?% left"
    r"\s*·\s*resets [^\n]+\s*·\s*/status$", re.I)
# Working: Codex's "• Working (12s • esc to interrupt)", or Claude Code's spinner, whatever is in
# its brackets: "✶ Deciphering…" as it starts, "(running UserPromptSubmit hook · 0s)", "(4s ·
# thinking)" (a long while, on high effort), "(9s · ↓ 1.2k tokens)", "(running Stop hook · 21s …)".
ACTIVITY_ROW = re.compile(
    r"^[•●✻✽✶✢✳·*]\s+[^()\n]+\((?:\d+[hms]\s*)+[•·][^)\n]*"
    r"(?:esc to interrupt|tokens\b)[^)\n]*\)(?:\s*[·•].*)?[ \t]*$"
    r"|^[✻✽✶✢✳·*]\s+[A-Z][\w'-]*…(?:\s+\([^)\n]*\))?(?:\s*[·•][^\n]*)?[ \t]*$", re.I)
COMPLETION_ROW = re.compile(
    r"^(?:Worked for |[✻✽✶✢✳]\s+[^\n]+?\s+for )\d+(?:\.\d+)?(?:ms|[hms])\b[^\n]*$", re.I)
COMPLETED_AT = re.compile(
    r"^done\s+(?:(?:[A-Z][a-z]{2,8}\s+\d{1,2}(?:,\s*\d{4})?|today|yesterday)\s+at\s+)?"
    r"\d{1,2}:[0-5]\d(?::[0-5]\d)?(?:\s*[AP]M)?$", re.I)
RECAP_HEADER = re.compile(r"^[─━]+\s*Conversation recap\s*[─━]+\s*$", re.I)
EDITOR_BORDER = re.compile(r"^[─━]{8,}\s*$")
CODEX_STATUS = re.compile(r"^(?:GPT-|gpt-).+ · .+(?:left|context)")
TOOL_PREFIX = re.compile(r'Ran |Failed \(exit |Exited \(status \d+\) |Explored\b|Edited |Called |Searched |Read \d+ |Wrote |Updated (?:plan|file)|(?:Bash|Read|Write|Edit|Grep|Glob|WebSearch|WebFetch|Task)\(')


def terminal_rows(text):
    """terminal_rows of this text, parsed once: a scan tick reads one screen five times over
    (classify, completion, observation, interrupted, background work), and an unchanged screen
    again every tick: the parse was half the poll thread's CPU. Rows are an immutable tuple."""
    return _terminal_rows(str(text))


@functools.lru_cache(maxsize=256)
def _terminal_rows(text):
    return tuple(_parse_terminal_rows(text))


def _parse_terminal_rows(text):
    """Separate terminal UI regions from content before matching or rendering.

    The reader uses the same row kinds; shared fixtures keep the two paths in
    agreement. Never apply this to original structured conversation messages.
    """
    lines = str(text).splitlines()
    editor, codex_footer = None, None
    # Codex's model/status row starts the footer below its final input prompt.
    # Treat that region as UI, including new shortcut hints, not user content.
    for index in range(len(lines) - 1, -1, -1):
        if not re.match(r'^›(?:\s|$)', lines[index]):
            continue
        if not any(re.match(r'^[•●›❯■](?:\s|$)', line) for line in lines[index + 1:]):
            codex_footer = next((i for i in range(index + 1, len(lines))
                                 if CODEX_STATUS.match(lines[i].strip())), None)
        break
    # Claude draws the current editor between two full-width rules. Everything
    # below that closing rule is UI, including arbitrary custom status lines.
    # A later conversation marker means this is an older/quoted editor instead.
    for index in range(len(lines) - 1, 0, -1):
        if not re.match(r'^❯(?:\s|$)', lines[index]) or not EDITOR_BORDER.fullmatch(lines[index - 1]):
            continue
        end = next((i for i in range(index + 1, min(len(lines), index + 34))
                    if EDITOR_BORDER.fullmatch(lines[i])), None)
        if end is not None and not any(re.match(r'^[•●›❯■](?:\s|$)', line) for line in lines[end + 1:]):
            editor = index
            break
    rows, fence, fence_indent, recap_indent, role = [], None, 0, None, ''
    for index, line in enumerate(lines):
        trimmed = line.strip()
        indent = len(line) - len(line.lstrip())
        delimiter = re.match(r'^(`{3,}|~{3,})', trimmed)
        if fence and trimmed and indent < fence_indent:
            fence = None
        if editor is not None and index >= editor - 1:
            if fence:
                # A quoted editor must not hide prose after its closing fence.
                editor = None
            else:
                if index == editor:
                    rows.append(('editor', line))
                continue
        if codex_footer is not None and index >= codex_footer:
            if fence:
                codex_footer = None
            else:
                rows.append(('chrome', line))
                continue
        if fence or delimiter:
            rows.append(('content', line))
            if not fence:
                fence, fence_indent = delimiter[1], indent
            elif delimiter and delimiter[1][0] == fence[0] and len(delimiter[1]) >= len(fence):
                fence = None
            recap_indent = None
            continue
        if recap_indent is not None:
            if not trimmed:
                rows.append(('content', line))
                continue
            if indent >= recap_indent:
                continue
            recap_indent = None
        if ((indent == 0 and QUOTA_NOTICE.fullmatch(trimmed)) or QUOTA_FOOTER.fullmatch(trimmed)):
            continue
        # Claude Code's hint at the right, under a finished turn with a long context ("new task?
        # /clear to save 117.4k tokens"): its own, not the reply (as the screen reader has it).
        if re.fullmatch(r'new task\? /clear\b.*', trimmed):
            rows.append(('chrome', line))
            continue
        if RECAP_HEADER.fullmatch(line):
            recap_indent = 2
            continue
        recap = re.match(r'^(?:※\s+recap:\s*| {0,2}↳\s+Recap:\s*)', line, re.I)
        if recap and (line.startswith('※') or role not in ('input', 'queued', 'tool')):
            recap_indent = 2 if line.startswith('※') else indent + 2
            continue
        if trimmed == '(disable recaps in /config)':
            continue
        # Indented user examples and tool output retain their literal content.
        protected = indent > 0 and role in ('input', 'queued', 'tool')
        if not protected and (ACTIVITY_ROW.fullmatch(line) or COMPACTION_STATUS.fullmatch(line)):
            rows.append(('activity', line))
            continue
        if not protected and (COMPLETION_ROW.fullmatch(trimmed) or
                              (indent <= 2 and COMPLETED_AT.fullmatch(trimmed))):
            rows.append(('completion', line))
            continue
        marker = re.match(r'^[•●]\s+(.+)', line)
        if marker:
            role = ('queued' if marker[1].startswith('Queued follow-up inputs') else
                    'tool' if TOOL_PREFIX.match(marker[1]) else 'assistant')
        elif re.match(r'^[›❯](?:\s|$)', line):
            role = 'input'
        rows.append(('content', line))
    return rows


def terminal_content(text):
    """Drop recognized CLI notices, not original messages or arbitrary warnings.

    Keep this capture-only filter in sync with reader.js; shared fixtures test
    both paths. The raw terminal remains available unchanged.
    """
    return '\n'.join(line for kind, line in terminal_rows(text) if kind == 'content').rstrip('\n')


class BridgeError(Exception):
    pass


def validate_connection(value):
    kind = value.get("kind", "ssh")
    if kind not in ("local", "ssh"):
        raise BridgeError("Connection must be local or SSH.")
    label = str(value.get("label", "")).strip()[:80]
    target = str(value.get("target", "")).strip()
    if not label:
        raise BridgeError("Give this connection a name.")
    if kind == "ssh" and not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.@:\[\]-]{0,200}", target):
        raise BridgeError("Use an SSH host alias or user@hostname from your SSH config.")
    socket = str(value.get("socket", "")).strip()
    if socket and (not socket.startswith("/") or any(c in socket for c in "\n\r\x00")):
        raise BridgeError("A tmux socket must be an absolute path.")
    return {"id": value.get("id") or uuid.uuid4().hex[:12], "kind": kind,
            "label": label, "target": target, "socket": socket}


# Extra local tmux servers scanned beside the default one (`tmux -L <name>`): valerie runs its
# workspace terminals on its own server. Each is polled as a
# sibling connection "<local id>~<name>" (in memory, never listed as a host), but its agents
# report the local connection's id and label, and their ids end in "~<name>"
# ("razy:%10:224594:@9:293860~valerie", field `server`): pane ids repeat across servers, and a
# worker may only report ids that start "<node>:" under its one connection
# (federation.validate_worker_snapshot). Default-server ids are unchanged.
EXTRA_SERVERS = tuple(filter(None, os.environ.get("AGENT_HUB_EXTRA_TMUX", "valerie").split(",")))


def named_socket(name):
    """The socket `tmux -L name` would use, if that server's socket exists (else "")."""
    uid = os.getuid()
    for base in dict.fromkeys(filter(None, (os.environ.get("TMUX_TMPDIR"), f"/run/user/{uid}", "/tmp"))):
        path = os.path.join(base, f"tmux-{uid}", name)
        if os.path.exists(path):
            return path
    return ""


def sibling_connection(local, name):
    return {"id": f'{local["id"]}~{name}', "kind": "local", "label": f'{local["label"]} ({name})',
            "target": "", "socket": named_socket(name), "tmux_name": name, "sibling_of": local["id"],
            "owner_label": local["label"]}


def tmux(connection, args):
    return ["tmux", *(["-S", connection["socket"]] if connection.get("socket") else []), *args]


def run(connection, args, stdin=None, timeout=8):
    return run_command(connection, tmux(connection, args), stdin=stdin, timeout=timeout)


def run_command(connection, command, stdin=None, timeout=8):
    result = execute(connection, command, stdin=stdin, timeout=timeout)
    if result.returncode:
        raise BridgeError(failure(result))
    return result.stdout


def failure(result):
    return (result.stderr.strip() or "tmux command failed")[:400]


def execute(connection, command, stdin=None, timeout=8):
    if connection["kind"] == "ssh":
        command = ["ssh", "-a", "-o", "ForwardAgent=no", "-o", "BatchMode=yes", "-o", "ConnectTimeout=4",
                   "-o", "StrictHostKeyChecking=yes", "-o", "ServerAliveInterval=3",
                   "-o", "ServerAliveCountMax=1", "--", connection["target"], shlex.join(command)]
    try:
        return subprocess.run(command, input=stdin, capture_output=True, text=True,
                              timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BridgeError(str(exc)) from exc


def runtime_for(command):
    return next((kind for kind in RUNTIMES if kind in command.lower()), None)


SHELLS = ("sh", "bash", "zsh", "fish", "dash")


def proc_children(pid):
    """[pid]'s children on this host, from /proc (each thread's own list)."""
    kids = []
    try:
        for task in os.listdir(f"/proc/{pid}/task"):
            with open(f"/proc/{pid}/task/{task}/children") as f:
                kids += f.read().split()
    except OSError:
        pass  # gone
    return kids


def local_processes(roots=None, depth=0):
    """This host's processes as processes() gives them, plus each one's name (as `ps -o comm`), by
    PID: [roots] (all of them when None) and their descendants [depth] levels down, read from /proc.
    Running ps for it twice a second cost a tenth of a core, and reading all of /proc every scan
    still a fifth: the scan only asks about the few processes under the agents' panes."""
    hz, uptime = os.sysconf("SC_CLK_TCK"), float(Path("/proc/uptime").read_text().split()[0])
    frontier = list(roots) if roots is not None else [pid for pid in os.listdir("/proc") if pid.isdigit()]
    table, level = {}, 0
    while frontier:
        below = []
        for pid in frontier:
            if pid in table:
                continue
            try:
                with open(f"/proc/{pid}/stat", "rb") as f:
                    stat = f.read()
                with open(f"/proc/{pid}/cmdline", "rb") as f:
                    command = f.read()
            except OSError:
                continue  # gone since the listing
            close = stat.rindex(b")")
            name = stat[stat.index(b"(") + 1:close].decode(errors="replace")
            fields = stat[close + 2:].split()  # from the state on: ppid is [1], tpgid [5], start time [19]
            args = re.sub(r"[\0\t\n\r]", " ", command.rstrip(b"\0").decode(errors="replace")) or f"[{name}]"  # as ps shows it
            table[pid] = (fields[1].decode(), max(int(uptime - int(fields[19]) / hz), 0), args, fields[5].decode(), name)
            if level < depth:
                below += proc_children(pid)
        frontier, level = below, level + 1
    return table


class _LocalChildren(dict):
    """shell_children for this host, read per parent as asked rather than for every process."""
    def __missing__(self, pid):
        names = self[pid] = [row[4] for row in local_processes(proc_children(pid)).values()]
        return names

    def get(self, pid, default=None):
        return self[pid]


def shell_children(connection):
    """Each process's children's names, by parent PID, on the connection's host. A shell started as
    `zsh -lc 'claude …; exec zsh'` stays in front of the agent it runs, so its pane's current command
    reads zsh while Claude is at work in it; what runs under that shell tells."""
    if connection["kind"] == "local":
        return _LocalChildren()
    children = {}
    for line in run_command(connection, ["ps", "-e", "-o", "ppid=,comm="]).splitlines():
        parent, _, name = line.strip().partition(" ")
        children.setdefault(parent, []).append(name.strip())
    return children


SHELL_WAIT = 10
# Claude Code's Bash tool: `zsh -c source <snapshot> … && eval '<command>' … && pwd -P >| /tmp/claude-…-cwd`.
CLAUDE_EVAL = re.compile(r"""eval '((?:[^']|'"'"')*)'(?=[^']*&& pwd -P >\| \S*claude-)""")


def processes(connection, roots=None, depth=0):
    """Every process on the connection's host: (parent PID, seconds running, its command line, its
    terminal's foreground process group or -1) by PID. On this host, only [roots] and their
    descendants [depth] levels down when roots are given (ps elsewhere lists all of them)."""
    if connection["kind"] == "local":
        return {pid: row[:4] for pid, row in local_processes(roots, depth).items()}
    table = {}
    for line in run_command(connection, ["ps", "-e", "-ww", "-o", "pid=,ppid=,tpgid=,etimes=,args="]).splitlines():
        values = line.split(None, 4)
        if (len(values) >= 4 and values[0].isdigit() and values[1].isdigit()
                and values[2].lstrip("-").isdigit() and values[3].isdigit()):
            table[values[0]] = (values[1], int(values[3]), values[4] if len(values) > 4 else "", values[2])
    return table


def shell_command(args, runtime):
    """The command a shell under an agent runs, as its tool gave it: Claude's from its eval, Codex's
    after `-c`/`-lc`. None for anything else under it (its hooks, MCP servers)."""
    words = args.split(" ", 1)
    if words[0].rsplit("/", 1)[-1] not in SHELLS or len(words) < 2:
        return None
    if runtime == "claude":
        found = CLAUDE_EVAL.findall(words[1])
        return found[-1].replace("'\"'\"'", "'").strip() if found else None
    for flag in (" -lc ", " -c "):
        if flag in " " + words[1]:
            return (" " + words[1]).split(flag, 1)[1].strip().strip("'\"").strip() or None
    return None


def waiting_on(table, pid, runtime, now):
    """What the agent at [pid] waits on: a command run by its tool under it (within three levels, for a
    Claude started under a shell that stays in front) for SHELL_WAIT seconds or more, the longest
    running; {"command", "since"} or None."""
    found, level, parents = [], 0, {pid}
    while parents and level < 3:
        level += 1
        kids = {p for p, process in table.items() if process[0] in parents}
        for kid in kids:
            command = shell_command(table[kid][2], runtime)
            if command and table[kid][1] >= SHELL_WAIT:
                found.append((table[kid][1], command))
        parents = kids
    if not found:
        return None
    running, command = max(found)
    return {"command": command[:300], "since": round(now - running)}


def parse_panes(output, connection):
    found = {}
    children = None
    for line in output.splitlines():
        values = line.split(SEP)
        if len(values) != len(FIELDS):
            continue
        pane = dict(zip(FIELDS, values))
        if pane["role"] in ("terminal", "editor", "supervisor"):
            continue
        runtime = runtime_for(pane["command"])
        if not runtime and pane["command"] in SHELLS:
            # (Looked up once a pass, and only when a shell is in front somewhere.)
            if children is None:
                try:
                    children = shell_children(connection)
                except BridgeError:
                    children = {}
            runtime = next(filter(None, map(runtime_for, children.get(pane["pid"], []))), None)
        if not runtime and pane["role"] != "agent":
            continue
        if pane["primary"] and pane["primary"] != pane["pane"]:
            continue
        owner = connection.get("sibling_of") or connection["id"]
        key = f'{owner}:{pane["pane"]}:{pane["pid"]}:{pane["window"]}'
        pane.update(id=key, connection_id=owner, connection_label=connection.get("owner_label", connection["label"]),
                    runtime=runtime or "exited", live=bool(runtime) and pane["dead"] != "1")
        pane["state"] = {"needs-input": "waiting", "error": "blocked", "busy": "running"}.get(
            pane["state"], pane["state"] or "unknown")
        if not pane["live"]:
            pane.update(state="idle", summary="Agent exited; shell remains")
        pane["title"] = pane["window_name"] or pane["cwd"].rstrip("/").split("/")[-1] or pane["pane"]
        pane["summary"] = pane["summary"] or "No lifecycle hook yet"
        pane["observed_at"] = time.time()
        # Linked windows appear in multiple sessions; prefer the visible owner.
        if key not in found or found[key]["session"].startswith("__"):
            found[key] = pane
    return list(found.values())


def window_order(agent):
    """Use visible window numbers; states, names and activity never affect order."""
    def number(value):
        match = re.fullmatch(r'[$@%]?(\d+)', str(value))
        return int(match[1]) if match else float('inf')
    return (number(agent.get('window_index')), number(agent.get('session_id')),
            str(agent.get('session', '')), number(agent.get('pane_index')),
            number(agent.get('window')), number(agent.get('pane')), str(agent.get('id', '')))


SIGNATURE = "#{pane_id} #{window_activity} #{history_size} #{cursor_x} #{cursor_y} #{pane_width}x#{pane_height} #{pane_dead} #{pane_current_command}"


def pane_signatures(connection):
    """{pane id: (signature, its window's last output, epoch s)} in one tmux call. tmux 3.x has
    no per-pane activity: window_activity moves on any output (in-place redraws included)."""
    found = {}
    for line in run(connection, ["list-panes", "-a", "-F", SIGNATURE]).splitlines():
        pane, _, rest = line.partition(" ")
        activity = rest.split(" ", 1)[0]
        found[pane] = (rest, int(activity) if activity.isdigit() else 0)
    return found


def capture(connection, pane, lines=100):
    return trimmed(run(connection, ["capture-pane", "-p", "-J", "-t", pane, "-S", str(-lines)]), lines)


def trimmed(text, lines):
    # Full-width redraws can pad every row with hundreds of spaces. Remove
    # that padding before bounding the capture, or it discards real messages.
    return '\n'.join(line.rstrip() for line in text.splitlines())[-(200000 if lines > 150 else 24000):]


def captures(connection, requests):
    """capture() of each (pane, lines), all in one tmux call. A pane that fails gets the BridgeError for
    each of its captures; tmux skips the rest of a call after a failed command, so they're asked again."""
    results, pending = {}, list(enumerate(requests))
    while pending:
        # '##' prints as '#': the marker in the output is never the one in this call's own command line.
        token, args = uuid.uuid4().hex, []
        for n, (_, (pane, lines)) in enumerate(pending):
            args += ["capture-pane", "-p", "-J", "-t", pane, "-S", str(-lines), ";",
                     "display-message", "-p", f"{token}##{n}", ";"]
        try:
            result = execute(connection, tmux(connection, args[:-1]))
        except BridgeError as error:
            results.update((i, error) for i, _ in pending)
            break
        start = 0
        for n, (i, (_, lines)) in enumerate(pending):
            end = result.stdout.find(f"{token}#{n}\n", start)
            if end < 0:
                break
            results[i] = trimmed(result.stdout[start:end], lines)
            start = end + len(f"{token}#{n}\n")
        else:
            break
        error, pane = BridgeError(failure(result)), pending[n][1][0]
        results.update((i, error) for i, (other, _) in pending[n:] if other == pane)
        pending = [request for request in pending[n:] if request[1][0] != pane]
    return [results[i] for i in range(len(requests))]


def capture_terminal(connection, pane, lines=150):
    """Read-only styled capture. Never pass its escapes into conversation parsers."""
    while True:
        text = run(connection, ['capture-pane', '-p', '-e', '-J', '-t', pane, '-S', str(-lines)])
        if len(text) <= 2 * 1024 * 1024:
            return text
        # Recapture a shorter history so tmux emits its correct initial style.
        # Cutting the beginning of an ANSI string would lose that state.
        if not lines:
            raise BridgeError('Terminal capture is too large')
        lines //= 2


def terminal_theme(connection):
    try:
        value = run(connection, ['show-environment', '-g', 'TMUX_COLOR_SCHEME']).strip()
        return 'light' if value == 'TMUX_COLOR_SCHEME=light' else 'dark'
    except BridgeError:
        return 'dark'


def capacity_error(pane, output):
    """Only the current Codex UI error, never an old error above a later turn."""
    if pane.get("runtime") != "codex" or not pane.get("live"):
        return False
    errors = list(CAPACITY.finditer(output))
    if not errors:
        return False
    after = output[errors[-1].end():]
    # A later warning can be a different runtime failure. Routine quota
    # footers are informational and do not replace the capacity failure.
    after = '\n'.join(line for line in after.splitlines()
                      if not QUOTA_NOTICE.fullmatch(line.strip()) and not QUOTA_FOOTER.fullmatch(line.strip()))
    if re.search(r"^(?:[•●■] |⚠\ufe0f? |Worked for |Turn interrupted)", after, re.M):
        return False
    # The current editor is allowed; a submitted subsequent input plus a new
    # editor means this error belongs to an earlier turn.
    return len(re.findall(r"^›(?:\s|$)", after, re.M)) <= 1


def empty_codex_editor(pane, output):
    """Check the real cursor and unjoined screen before automatic input."""
    if pane.get("in_mode") != "0":
        return False
    try:
        row, column = int(pane["cursor_y"]), int(pane["cursor_x"])
        lines = output.splitlines()
        line = lines[row] if 0 <= row < len(lines) else ""
    except (KeyError, ValueError, TypeError):
        return False
    prompt = re.fullmatch(r"›(?: (?P<text>.*))?", line)
    text = (prompt["text"] or "").strip() if prompt else ""
    return bool(prompt and column == 2 and (not text or text in CODEX_PLACEHOLDERS))


def terminal_completion(output):
    """A current completion footer, never a missing spinner or an old timer."""
    rows = terminal_rows(output.rstrip())
    prompts = [i for i, (_, line) in enumerate(rows) if re.match(r'^[›❯](?:\s|$)', line)]
    if not prompts:
        return False
    end = prompts[-1]
    completed = [i for i, (kind, line) in enumerate(rows[:end])
                 if kind == 'completion' and COMPLETION_ROW.fullmatch(line.strip())]
    if not completed:
        return False
    # The footer follows the answer. A newer prompt, tool step, commentary or
    # active indicator means that an earlier completed turn is no longer current.
    return all(kind in ('chrome', 'completion') or not line.strip()
               for kind, line in rows[completed[-1] + 1:end])


def handoff_state(agent):
    status = agent.get('state') if agent.get('live', True) else 'exited'
    if agent.get('live', True) and agent.get('activity_confirmed'):
        return 'running'
    if agent.get('recovery', {}).get('status') in ('retrying', 'checking', 'waiting'):
        return 'recovering'
    if status == 'done' and agent.get('runtime') in ('codex', 'claude') and not agent.get('completion_confirmed'):
        return 'unknown'
    return status


def handoff_delay(agent):
    # An explicit completed turn needs only a brief check for resumed/queued
    # work. Inferred terminal states retain the conservative settling window.
    return 1 if handoff_state(agent) == 'done' and agent.get('completion_confirmed') else 6


def classify(pane, output):
    """Visible UI signals override stale hook states; never interpret scrollback."""
    rows = terminal_rows(output.rstrip())[-24:]
    footer = '\n'.join(line for _, line in rows)
    state, summary = pane["state"], pane["summary"]
    if not pane["live"]:
        return state, summary
    if pane["runtime"] == "codex":
        if re.search(r"^\s*(?:› )?(?:approval requested:|needs your approval|do you want to approve|would you like to (?:run|apply))|^\s*.*enter to submit (?:answer|all)", footer, re.I | re.M):
            return "waiting", "Needs a decision in the agent"
        if any(kind == 'activity' for kind, _ in rows):
            return "running", "Working"
        if capacity_error(pane, output):
            return "blocked", "Selected model is at capacity"
        # A newly opened CLI can inherit the window's old lifecycle hook.
        # Its welcome screen is not a completed response from the new process.
        welcome = list(re.finditer(r"^\s*[│|]?\s*>_\s+OpenAI Codex\s*\(v[^\n]+", footer, re.M))
        if welcome and not re.search(r"^\s*•\s|^\s*Worked for ", footer[welcome[-1].end():], re.M):
            return "idle", "Ready for a new task"
        if terminal_completion(output):
            return "done", "Turn ended; ready for review"
        # This prompt is sufficient for manual terminal controls, but is only
        # a candidate state. observation() requires proof before a handoff.
        if re.search(r"^\s*›(?:\s|$)", footer, re.M) and state == "running":
            return "done", "Turn ended; ready for review"
    if pane["runtime"] == "claude":
        if claude_menu(footer):
            return "waiting", "Needs approval in the agent"
        if any(kind == 'activity' for kind, _ in rows):
            return "running", "Working"
        if terminal_completion(output):
            return "done", "Turn ended; ready for review"
        if re.search(r"^\s*❯\s*$", footer, re.M) and state == "running":
            return "done", "Turn ended; ready for review"
    return state, summary


def background_work(screen):
    """Whether the agent's last turn ended with work it started still going in the background:
    Claude Code's "✻ Baked for 1m 13s · done 1:33 AM · 1 shell still running". A turn that ends
    so is a progress report, not the end of the work. A shell merely left running ("· 1 shell" in
    the status line) after a turn that was interrupted, or before a newer message, isn't."""
    lines = [line for line in screen.rstrip().split('\n') if line.strip()]
    done = max((i for i, line in enumerate(lines) if re.search(r'·\s*done\b', line)), default=None)
    if done is None:
        return False
    if any('Interrupted' in line or re.match(r'^\s*❯\s*\S', line) for line in lines[done + 1:]):
        return False
    return bool(re.search(r'\d+\s+(?:shells?|monitors?|background tasks?)\s+still running', lines[done]))


def interrupted(screen):
    """Whether the agent's last turn on screen was interrupted (Claude Code's "⎿ Interrupted · What
    should Claude do instead?" after the last message you sent): its log may still say the turn is
    open, but it isn't working."""
    rows = [line for kind, line in terminal_rows(screen.rstrip()) if kind != 'editor']
    sent = max((i for i, line in enumerate(rows) if re.match(r'^❯\s+\S', line)), default=-1)
    return any(re.match(r'^\s*⎿\s+Interrupted\b', line) for line in rows[sent + 1:])


def observation(pane, output):
    state, summary = classify(pane, output)
    completed = state == 'done' and terminal_completion(output)
    if pane.get('runtime') in ('codex', 'claude') and state == 'done' and not completed:
        state, summary = 'unknown', 'Waiting for a verified turn state'
    rows = terminal_rows(output.rstrip())
    active = next((line.strip() for kind, line in reversed(rows[-24:]) if kind == 'activity'), "") if state == "running" else ""
    phase = "Compacting" if COMPACTION_STATUS.fullmatch(active) else "Waiting for terminal" if "waiting for background terminal" in active.lower() else "Working"
    duration = re.search(r"\((?P<time>(?:\d+[hms]\s*)+)(?:[•·]|\))", active)
    elapsed = sum(int(value) * {"h": 3600, "m": 60, "s": 1}[unit] for value, unit in re.findall(r"(\d+)([hms])", duration.group('time'))) if duration else None
    content = "\n".join(line.rstrip() for line in terminal_content(output).splitlines()
                        if line.strip() and "esc to interrupt" not in line.lower()
                        and not COMPACTION_STATUS.fullmatch(line)
                        and not re.match(r"^\s*(?:[›❯]|(?:GPT-|gpt-)|← for agents|Worked for )", line))
    return {"state": state, "summary": summary, "activity_phase": phase if active else "",
            "activity_elapsed": elapsed, "activity_confirmed": bool(active),
            "completion_confirmed": completed,
            "capacity_error": state == "blocked" and capacity_error(pane, output),
            # (its ticking timers masked: "1m 25s" -> "1m 26s" is no new activity)
            "activity_fingerprint": fingerprint(steady(content)), "observed_at": time.time()}


def fingerprint(text):
    return hashlib.sha256(text.encode()).hexdigest()[:20]


def list_agents(connection):
    agents = parse_panes(run(connection, ["list-panes", "-a", "-F", FORMAT]), connection)
    if not agents:
        return agents
    pids = ",".join(sorted({a["pid"] for a in agents if a["pid"].isdigit()}))
    if not pids:
        raise BridgeError("Could not identify the agent processes.")
    # What each agent waits on, if a command its tool ran is still going (see waiting_on). (Its state
    # isn't known yet: it's read from its screen after this.) The same table has their foregrounds.
    try:
        table = processes(connection, pids.split(","), 3)  # (waiting_on looks three levels down)
    except BridgeError:
        table = {}
    foregrounds = {pid: table[pid][3] for pid in pids.split(",") if pid in table and table[pid][3].isdigit()}
    if not foregrounds:
        for line in run_command(connection, ["ps", "-o", "pid=,tpgid=", "-p", pids]).splitlines():
            values = line.split()
            if len(values) == 2 and values[0].isdigit() and values[1].isdigit():
                foregrounds[values[0]] = values[1]
    now = time.time()
    for agent in agents:
        foreground = foregrounds.get(agent["pid"])
        agent["foreground_pid"] = foreground or ""
        agent["id"] += ":" + agent["foreground_pid"]
        if connection.get("tmux_name"):
            agent["id"] += "~" + connection["tmux_name"]
            agent["server"] = connection["tmux_name"]
        if not foreground:
            agent.update(live=False, state="unknown", summary="Foreground process unavailable; refresh before controlling")
        shell = waiting_on(table, agent["pid"], agent["runtime"], now) if agent["live"] else None
        if shell:
            agent["shell"] = shell
    return agents


def verify_agent(connection, expected):
    actual = list_agents(connection)
    current = next((a for a in actual if a["id"] == expected["id"]), None)
    if current is None or not current["live"]:
        raise BridgeError("That agent is no longer running. Refresh before sending.")
    return current


def claude_menu(screen):
    """Whether a Claude Code menu (a question, a permission prompt) is open: its highlighted
    choice is the last ❯ on the screen. Claude Code marks your past messages and its input box
    with ❯ too, so "❯ 1. ..." can be a message of yours; but an open menu takes the input box's
    place, and the input box sits right under a rule."""
    lines = [re.sub(r'^\s*[│┃]\s?', '', re.sub(r'\x1b\[[0-9;?]*[A-Za-z]', '', line)).rstrip() for line in screen.split('\n')]
    marks = [i for i, line in enumerate(lines) if re.match(r'^\s*❯', line)]
    if not marks or not re.match(r'^\s*❯\s*\d+\.\s+\S', lines[marks[-1]]):
        return False
    above = next((line.strip() for line in reversed(lines[:marks[-1]]) if line.strip()), '')
    return not re.match(r'^[─━]{8,}', above)


def dismiss_menu(connection, current):
    """Closes the open Claude Code menu with Esc, as one would in the terminal before typing a
    message instead of choosing (a permission is declined, a question left unanswered)."""
    run(connection, ["send-keys", "-t", current["pane"], "Escape"])
    for _ in range(20):
        time.sleep(.1)
        if not claude_menu(capture(connection, current["pane"], 0)):
            return
    raise BridgeError("Its menu didn't close; nothing was sent.")


def send(connection, agent, message):
    current = verify_agent(connection, agent)
    state, _ = classify(current, capture(connection, current["pane"], 0))
    if state == "running":
        raise BridgeError("This agent is working. Pause it before sending a new instruction.")
    # A message sent while Claude asks: the menu is closed first, and the message is the answer.
    if state == "waiting" and current.get("runtime") == "claude":
        dismiss_menu(connection, current)
        current = verify_agent(connection, agent)
    elif state == "waiting":
        raise BridgeError("This agent has an interactive decision. Resolve it in tmux first.")
    if not isinstance(message, str) or not message.strip() or len(message) > 12000 or "\x00" in message:
        raise BridgeError("Send a message between 1 and 12,000 characters.")
    # A paste goes in after whatever is in Claude's box: a stray key left there ("a") would
    # become the start of the message. Only an empty box takes it, as for a queued message.
    if current.get("runtime") == "claude":
        from claude_models import empty_editor
        # Between two steps of a turn Claude can look idle for a moment with its cursor
        # outside the box: look again for a second before calling it a draft, and say
        # it is working when that is what it turns out to be.
        for attempt in range(6):
            screen = capture(connection, current["pane"], 0)
            if empty_editor(current, screen, capture_terminal(connection, current["pane"], 0)):
                break
            if attempt:
                state, _ = classify(current, screen)
                if state == "running":
                    # mid-turn after all: Claude takes it as a queued message
                    return queue(connection, agent, message)
            if attempt == 5:
                raise BridgeError("This agent has a terminal draft. Clear it before sending.")
            time.sleep(0.2)
            current = verify_agent(connection, agent)
        submit(connection, current, message)
        return
    paste(connection, current, message)


def queue(connection, agent, message):
    """Use Codex's native deferred-input key; never interrupt the current turn.

    Claude Code holds a message typed mid-turn and takes it when it can, so for Claude the
    message is typed into its input box with Enter, but only while that box is empty (no draft
    of the user's, no menu open).
    """
    current = verify_agent(connection, agent)
    if current.get('runtime') == 'claude':
        if not isinstance(message, str) or not message.strip() or len(message) > 12000 or '\x00' in message:
            raise BridgeError('Queue a message between 1 and 12,000 characters.')
        screen = capture(connection, current['pane'], 0)
        state, _ = classify(current, screen)
        if state == 'waiting':
            dismiss_menu(connection, current)
            screen = capture(connection, current['pane'], 0)
            state, _ = classify(current, screen)
        from claude_models import empty_editor
        if not empty_editor(current, screen, capture_terminal(connection, current['pane'], 0)):
            raise BridgeError('This agent has a terminal draft or open menu. Finish it before sending.')
        submit(connection, current, message)
        return 'queued' if state == 'running' else 'sent'
    if current.get('runtime') != 'codex':
        raise BridgeError('Queuing is available for Codex and Claude agents.')
    if not isinstance(message, str) or not message.strip() or len(message) > 12000 or '\x00' in message:
        raise BridgeError('Queue a message between 1 and 12,000 characters.')
    if message.lstrip().startswith(('/', '!')):
        raise BridgeError('Queue a plain-text instruction. Use the terminal for slash or shell commands.')
    screen = run(connection, ['capture-pane', '-p', '-t', current['pane'], '-S', '0'])
    state, _ = classify(current, screen)
    if state == 'waiting':
        raise BridgeError('This agent has an interactive decision. Resolve it in tmux first.')
    if not empty_codex_editor(current, screen):
        raise BridgeError('This agent has a terminal draft or open menu. Finish it before queuing.')
    # Tab queues during a turn and submits when idle. Enter can steer a running
    # Codex turn, so use Tab even if it finishes between the check and paste.
    paste(connection, current, message, key='Tab')
    return 'queued' if state == 'running' else 'sent'


def paste(connection, current, message, key='Enter'):
    buffer = "hub-" + uuid.uuid4().hex[:12]
    run(connection, ["load-buffer", "-b", buffer, "-", ";", "paste-buffer", "-p", "-d",
                     "-b", buffer, "-t", current["pane"]], stdin=message)
    # Claude Code folds a long paste into a "[Pasted text #1 +3 lines]" chip, and an Enter that
    # arrives while it does is lost: the message would sit in the box unsent.
    time.sleep(PASTE_SETTLE)
    run(connection, ["send-keys", "-t", current["pane"], key])


PASTE_SETTLE = .3


def submit(connection, current, message):
    """Pastes [message] into Claude's box with Enter, and sees it leave the box. Now and then the
    Enter is lost (a busy Claude still taking the paste in) and the message sits in the box unsent:
    Enter again, but only while the box still holds it (never on a menu, or a box it has left)."""
    paste(connection, current, message)
    for wait in SUBMIT_CHECKS:
        time.sleep(wait)
        if in_box(capture(connection, current["pane"], 0), capture_terminal(connection, current["pane"], 0), message):
            run(connection, ["send-keys", "-t", current["pane"], "Enter"])
        # Done once it shows above the box, sent or queued. (An empty box alone may be a paste
        # not drawn yet: its Enter can still be lost.)
        elif taken(capture(connection, current["pane"], 200), message):
            return
    if in_box(capture(connection, current["pane"], 0), capture_terminal(connection, current["pane"], 0), message):
        raise BridgeError("The message is in its terminal box but Claude didn't take it. Press Enter there.")


SUBMIT_CHECKS = (.5, 1, 2)


def taken(screen, message):
    """[message]'s first words are on [screen] above Claude's input box (sent, or queued)."""
    lines = screen.split('\n')
    rules = [i for i, line in enumerate(lines) if EDITOR_BORDER.fullmatch(line)]
    above = re.sub(r'\s+', '', ''.join(lines[:rules[-2]] if len(rules) >= 2 else lines))
    start = re.sub(r'\s+', '', message)[:30]
    return bool(start) and start in above


def in_box(screen, styled, message):
    """Claude's input box, the last one on [screen] (between its two rules), holds [message]: its
    first words, or the chip a long paste folds into. A grey suggestion ([styled] shows it dim)
    is not a message, even one with the same words."""
    lines = screen.split('\n')
    rules = [i for i, line in enumerate(lines) if EDITOR_BORDER.fullmatch(line)]
    if len(rules) < 2 or not lines[rules[-2] + 1].startswith('❯'):
        return False
    top, bottom = rules[-2], rules[-1]
    from claude_models import only_dim
    rows = styled.split('\n')
    if len(rows) == len(lines) and only_dim(rows[top + 1]):
        return False
    held = re.sub(r'\s+', '', ''.join(lines[top + 1:bottom]).lstrip('❯'))
    start = re.sub(r'\s+', '', message)[:30]
    return bool(start) and start in held or '[Pastedtext#' in held


def retry_capacity(connection, agent):
    current = verify_agent(connection, agent)
    # Keep wrapped screen rows intact so cursor_y addresses the actual editor.
    screen = run(connection, ["capture-pane", "-p", "-t", current["pane"], "-S", "0"])
    if classify(current, screen)[0] != "blocked" or not capacity_error(current, screen):
        raise BridgeError("Capacity error cleared; no retry sent")
    if not empty_codex_editor(current, screen):
        raise BridgeError("Retry waits for an empty terminal input")
    paste(connection, current, "continue")


def rename(connection, agent, name):
    if not isinstance(name, str) or not name.strip() or len(name) > 80 or any(ord(c) < 32 or ord(c) == 127 for c in name):
        raise BridgeError("Use a window name of 1–80 characters without control characters.")
    current = verify_agent(connection, agent)
    # Address the immutable window ID, never a name that can match another window.
    run(connection, ["set-option", "-w", "-t", current["window"], "automatic-rename", "off", ";",
                     "set-option", "-w", "-t", current["window"], "allow-rename", "off", ";",
                     "rename-window", "-t", current["window"], "--", name.strip()])


CHOICE_ROW = r'(?m)^\s*(?:[│┃]\s*)?[❯›>↑↓]?\s*{}\.\s+\S'


def choose(connection, agent, number):
    """Picks numbered choice [number] in the menu the agent is waiting on, with that one key.

    Claude Code's menus take the number key alone; Enter after it would carry on to whatever comes
    next. The key is only sent while that choice is on its screen, so it never lands as typing.
    """
    if not isinstance(number, int) or isinstance(number, bool) or not 1 <= number <= 9:
        raise BridgeError("Choose an option from 1 to 9.")
    current = verify_agent(connection, agent)
    press(connection, current, number, capture(connection, current["pane"], 0))


def press(connection, current, number, screen):
    if not re.search(CHOICE_ROW.format(number), screen):
        raise BridgeError("That choice is no longer on its screen.")
    if at := previewed(screen):
        # Here the number only moves the highlight (and its preview): Enter picks it.
        move(connection, current, number - at)
        run(connection, ["send-keys", "-t", current["pane"], "Enter"])
        return
    run(connection, ["send-keys", "-t", current["pane"], str(number)])


PREVIEW_HINT = re.compile(r'·\s*n to add notes\s*·')


def previewed(screen):
    """A question whose choices each show a preview beside them, open on [screen]: the number of
    the choice its highlight is on; None for any other menu. (Its number keys only move the
    highlight, so the hub's \"Chose 1\" left the UI agent's question open: 8 November.)"""
    lines = [re.sub(r'\x1b\[[0-9;?]*[A-Za-z]', '', line) for line in screen.split('\n')[-60:]]
    if not any(PREVIEW_HINT.search(line) for line in lines[-4:]):
        return None
    mark = next((m for line in lines if (m := re.match(r'^\s*❯\s*(\d+)\.\s', line))), None)
    return int(mark.group(1)) if mark else None


def answer(connection, agent, number, text):
    """Answers the question the agent is waiting on in the user's own words: picks its
    free-text choice [number] ("Type something."), which opens a field in its place, then types
    [text] there and presses Enter. In one taking several, its keys only tick boxes and its field
    is typed into where the cursor is: the cursor goes to that row, the words are typed, and it
    goes on (with the boxes ticked) from the Submit row under it."""
    if not isinstance(text, str) or not text.strip() or len(text) > 12000 or "\x00" in text:
        raise BridgeError("Answer with between 1 and 12,000 characters.")
    current = verify_agent(connection, agent)
    screen = capture(connection, current["pane"], 0)
    if boxes := several(screen):
        at, last = boxes
        if number != last:
            raise BridgeError("That choice is no longer on its screen.")
        move(connection, current, number - at)
        time.sleep(ANSWER_OPENS)
        paste(connection, current, text.strip(), key='Down')
        time.sleep(PASTE_SETTLE)
        run(connection, ["send-keys", "-t", current["pane"], "Enter"])
        return
    press(connection, current, number, screen)
    time.sleep(ANSWER_OPENS)
    paste(connection, verify_agent(connection, agent), text.strip())


ANSWER_OPENS = .5

SEVERAL_ROW = re.compile(r'^\s*(❯)?\s*(\d+)\.\s+\[[ ✔✓×xX]\]\s')
SUBMIT_ROW = re.compile(r'^\s*❯\s*Submit$')


def several(screen):
    """A question taking several (Claude's "pick any that apply", each choice in a box) open on
    [screen]: where its cursor is (a choice's number, or the Submit row under its last box) and its
    last box's number; None for any other menu."""
    lines = [re.sub(r'^\s*[│┃]\s?', '', re.sub(r'\x1b\[[0-9;?]*[A-Za-z]', '', line)).rstrip() for line in screen.split('\n')[-60:]]
    rows = [(m.group(1), int(m.group(2))) for line in lines if (m := SEVERAL_ROW.match(line))]
    if not rows:
        return None
    last = rows[-1][1]
    if any(SUBMIT_ROW.match(line) for line in lines):
        return last + 1, last
    at = next((n for mark, n in rows if mark), None)
    if at is None:
        # Its cursor on a row after the boxes ("Chat about this").
        mark = next((re.match(r'^\s*❯\s*(\d+)\.', line) for line in reversed(lines) if re.match(r'^\s*❯\s*\d+\.', line)), None)
        at = int(mark.group(1)) + 1 if mark else last + 1
    return at, last


def move(connection, current, rows):
    """Moves a menu's cursor [rows] down (up when fewer than none)."""
    if rows:
        run(connection, ["send-keys", "-t", current["pane"], *(["Down"] * rows if rows > 0 else ["Up"] * -rows)])


def go_on(connection, agent):
    """Goes on from a question taking several, with the boxes ticked: to its next question, or the
    review of the answers ("Submit answers"). The Submit row under the boxes does it from anywhere
    (→ doesn't, from its free-text field)."""
    current = verify_agent(connection, agent)
    boxes = several(capture(connection, current["pane"], 0))
    if not boxes:
        raise BridgeError("It isn't asking for several any more.")
    at, last = boxes
    move(connection, current, last + 1 - at)
    time.sleep(.2)
    run(connection, ["send-keys", "-t", current["pane"], "Enter"])


# Keys by name, as tmux knows them: Enter, Escape, Tab, the arrows and the like, F1–F12, any of
# them with Ctrl or Alt (the phone's ctrl and alt apply to whatever is pressed next: C-Home,
# M-Escape), and a character with Ctrl or Alt.
KEY = re.compile(r'(?:C-|M-|C-M-)?(?:Enter|Escape|Tab|BTab|BSpace|DC|IC|Up|Down|Left|Right|Home|End|PPage|NPage|Space|F(?:1[0-2]|[1-9]))'
                 r'|(?:C-|M-|C-M-)[a-z0-9@\[\]\\^_]')


def keys(connection, agent, keys):
    """Types into the agent's terminal as one would at it (the phone's terminal view): each item
    is {"text": ...}, typed as it is, or {"key": ...}, a key by name (see KEY). All are checked
    before any is typed; each is its own tmux command (text ending in ";" would otherwise read as
    tmux's command separator)."""
    if not isinstance(keys, list) or not 1 <= len(keys) <= 200:
        raise BridgeError("Send between 1 and 200 keys.")
    current = verify_agent(connection, agent)
    commands = []
    for k in keys:
        text = k.get('text') if isinstance(k, dict) else None
        name = k.get('key') if isinstance(k, dict) else None
        if isinstance(text, str) and 0 < len(text) <= 4000 and '\x00' not in text:
            commands.append(['send-keys', '-t', current['pane'], '-l', '--', text])
        elif isinstance(name, str) and KEY.fullmatch(name):
            commands.append(['send-keys', '-t', current['pane'], name])
        else:
            raise BridgeError("That isn't a key it can type.")
    for command in commands:
        run(connection, command)


def pane_size(connection, pane):
    """The pane's width and height in characters."""
    try:
        return [int(n) for n in run(connection, ['display-message', '-p', '-t', pane, '#{pane_width} #{pane_height}']).split()[:2]]
    except (BridgeError, ValueError):
        return None


def interrupt(connection, agent):
    current = verify_agent(connection, agent)
    state, _ = classify(current, capture(connection, current["pane"], 0))
    if state != "running":
        raise BridgeError("The agent is no longer working; no interrupt was sent.")
    run(connection, ["send-keys", "-t", current["pane"], "C-c"])


def launch(connection, cwd, prompt, runtime="codex", codex_model="", resume_id="", image_paths=None, claude_settings=None):
    if runtime not in ("codex", "claude"):
        raise BridgeError("Choose Codex or Claude.")
    if not isinstance(cwd, str) or not cwd.startswith("/") or any(c in cwd for c in "\n\r\x00"):
        raise BridgeError("Use an absolute project directory on the selected host.")
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 12000:
        raise BridgeError("Give the new agent a task.")
    command = [runtime]
    if resume_id:
        if not re.fullmatch(r"[0-9a-fA-F-]{36}", resume_id):
            raise BridgeError("Invalid branch session ID")
        command += ["resume", resume_id]
    if runtime == "codex" and codex_model:
        command += ["--model", codex_model]
    # The hub's own Claude hooks (claude_hooks.py, opt-in): a settings file on this host only.
    if runtime == "claude" and claude_settings and connection.get("kind") == "local":
        command += ["--settings", claude_settings]
    if image_paths:
        if runtime != 'codex' or not isinstance(image_paths, list) or len(image_paths) > 4 or any(
                not isinstance(path, str) or not path.startswith('/') or any(c in path for c in '\n\r\x00') for path in image_paths):
            raise BridgeError('Invalid image attachments for this branch.')
        for path in image_paths:
            command += ['--image', path]
    command += ["--", prompt]
    return agent_window(connection, cwd, command, "running", prompt)


def agent_window(connection, cwd, command, state, summary, pane=""):
    """Runs an agent command in a new window of AGENT_SESSION, or in place of
    `pane`'s process (respawn-pane keeps the pane, its window and its number)."""
    # Each new agent is a window of one session (AGENT_SESSION), not a session of its own.
    name = AGENT_SESSION
    window = cwd.rstrip("/").split("/")[-1] or "agent"
    window_id = ""
    if pane:
        run(connection, ["respawn-pane", "-k", "-t", pane, "-c", cwd, shlex.join(command)])
    else:
        try:
            run(connection, ["has-session", "-t", "=" + name])
            result = run(connection, ["new-window", "-d", "-t", "=" + name + ":", "-n", window,
                                      "-c", cwd, "-P", "-F", "#{pane_id} #{window_id}", shlex.join(command)])
        except BridgeError:
            result = run(connection, ["new-session", "-d", "-s", name, "-n", window,
                                      "-c", cwd, "-P", "-F", "#{pane_id} #{window_id}", shlex.join(command)])
        # (tmux's new-window: the window exists when it returns; -d leaves his own view alone,
        # valerie focuses its window off this reply)
        pane, _, window_id = result.strip().partition(" ")
    run(connection, ["set-option", "-p", "-t", pane, "@pane-role", "agent", ";",
                     "set-option", "-w", "-t", pane, "@agent-pane", pane, ";",
                     "set-option", "-w", "-t", pane, "@agent-state", state, ";",
                     "set-option", "-w", "-t", pane, "@agent-summary", summary[:180]])
    return {"pane": pane, "session": name, "window": window_id}


# The states the tmux status bar colours, in workbench.sh's words.
WORKBENCH_STATES = ("running", "waiting", "done", "idle", "blocked")


def set_state(connection, pane, state, summary):
    """[pane]'s agent state in tmux, the way its hooks set it (workbench.sh state: the window's
    options, an alert on a change, the preview kept, the status bar redrawn). In the background:
    a scan never waits for it."""
    workbench = Path.home() / ".local/bin/tmux/workbench.sh"
    if connection["kind"] != "local" or not workbench.exists():
        return
    environment = {**os.environ, "TMUX_WORKBENCH_TARGET_PANE": pane}
    threading.Thread(target=subprocess.run, args=([str(workbench), "state", state, summary[:240]],),
                     kwargs=dict(env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, timeout=10, check=False), daemon=True).start()


def resume_command(runtime, native_id, claude_settings=None, local=False):
    """The CLI that reopens a past session: `claude --resume <id>`, `codex resume <id>`."""
    if runtime not in ("codex", "claude"):
        raise BridgeError("Choose Codex or Claude.")
    if not isinstance(native_id, str) or not re.fullmatch(r"[0-9a-fA-F-]{36}", native_id):
        raise BridgeError("Invalid session ID")
    if runtime == "codex":
        return ["codex", "resume", native_id]
    command = ["claude", "--resume", native_id]
    if claude_settings and local:
        command += ["--settings", claude_settings]
    return command


def resume(connection, cwd, runtime, native_id, title="", pane="", claude_settings=None):
    """Reopens a past Claude Code / Codex session in its directory: in a new agent
    window, or in place of `pane` (an agent that is not working)."""
    if not isinstance(cwd, str) or not cwd.startswith("/") or any(c in cwd for c in "\n\r\x00"):
        raise BridgeError("Use an absolute project directory on the selected host.")
    command = resume_command(runtime, native_id, claude_settings, connection.get("kind") == "local")
    return agent_window(connection, cwd, command, "idle", title or "Resumed conversation", pane)
