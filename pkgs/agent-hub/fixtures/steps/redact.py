#!/usr/bin/env python3
"""(agent-hub copy of valerie spikes/agent-ui/fixtures/redact.py, extended for Codex
item_completed records and code-mode exec calls; same placeholder rules.)

Make a redacted fixture from a Claude Code session log (read-only input).

  python3 -I redact.py SESSION.jsonl FIRST LAST > claude-session.jsonl   (fixtures here: 51dc9d0d… lines 2560-2910)
  python3 -I redact.py --codex ROLLOUT.jsonl FIRST LAST > codex-rollout.jsonl

Keeps only the conversation records (user/assistant, not sidechains) whose line
numbers are in [FIRST, LAST), and only the fields a renderer reads: type, uuid,
parentUuid, timestamp, message{role, content, stop_reason} and toolUseResult.
Every string a person or tool wrote is replaced word by word with placeholder
words of the same length (the same word always maps to the same placeholder, so
a path in a tool call still matches the path in its result). Structure is kept:
markdown punctuation, newlines, diff signs, digits, tool names, JSON keys, and the
first word of shell commands from a short allowlist. Thinking text is dropped.
API request records, file snapshots and `originalFile` are not copied at all.
"""
import hashlib, json, re, sys

LOREM = ("lorem ipsum dolor sit amet consectetur adipiscing elit sed do eiusmod tempor incididunt ut labore et "
         "dolore magna aliqua enim ad minim veniam quis nostrud exercitation ullamco laboris nisi aliquip ex ea "
         "commodo consequat duis aute irure in reprehenderit voluptate velit esse cillum fugiat nulla pariatur "
         "excepteur sint occaecat cupidatat non proident sunt culpa qui officia deserunt mollit anim id est laborum "
         "curabitur pretium tincidunt lacus nulla gravida orci a odio nullam varius turpis et commodo pharetra "
         "fermentum mauris vitae ultricies leo integer malesuada nunc vel risus commodo viverra maecenas accumsan "
         "lacus vel facilisis volutpat").split()
BY_LEN = {}
for w in LOREM:
    BY_LEN.setdefault(len(w), []).append(w)
KEEP = {"cargo", "git", "grep", "rg", "sed", "ls", "cat", "nix", "python3", "bash", "cd", "find", "head", "tail",
        "wc", "echo", "process", "exited", "with", "code", "output", "chunk", "id", "wall", "time", "original", "token", "count", "seconds", "diff", "true", "false", "jq", "curl", "make", "rsync", "ssh", "test", "home", "zhenyu", "src",
        "public", "tmp", "nix-config", "valerie", "pkgs", "modules", "crates", "agent-hub", "md", "rs", "py", "nix",
        "json", "toml", "sh", "txt",
        # code-mode plan calls (tools.update_plan({plan:[{step, status}]})) keep their shape
        "tools", "update_plan", "plan", "step", "status", "explanation", "pending", "in_progress", "completed", "await", "const",
        "create", "update", "add", "delete"}

# Claude Code's own boilerplate at the start of a tool_result (not anyone's words): kept to its first
# sentence so denial/interrupt classification can be tested on the fixture.
HARNESS = ("Permission for this", "Permission to use", "The user doesn't want to proceed", "[Request interrupted", "Exit code ")

def harness(s):
    if not isinstance(s, str) or not s.startswith(HARNESS):
        return text(s) if isinstance(s, str) else s
    end = min([i for i in (s.find(". "), s.find(":"), s.find("\n")) if i > 0] or [len(s)])
    return s[:end] + text(s[end:])

def word(w):
    if w.lower() in KEEP or w.isdigit():
        return w
    h = int(hashlib.sha256(w.encode()).hexdigest(), 16)
    n = len(w)
    pool = BY_LEN.get(n)
    if pool:
        out = pool[h % len(pool)]
    else:  # glue shorter placeholder words to the same length
        out = ""
        while len(out) < n:
            p = LOREM[h % len(LOREM)]; h //= 7
            out += p if not out else p
        out = out[:n]
    return out.capitalize() if w[:1].isupper() else out

def text(s):
    return re.sub(r"[A-Za-z][A-Za-z0-9_-]*", lambda m: word(m.group(0)), s)

def scrub(v):
    if isinstance(v, str):
        return text(v)
    if isinstance(v, list):
        return [scrub(x) for x in v]
    if isinstance(v, dict):
        return {k: scrub(x) for k, x in v.items() if k != "originalFile"}
    return v

def part(p):
    t = p.get("type")
    if t == "text":
        return {"type": "text", "text": text(p["text"])}
    if t == "thinking":
        return {"type": "thinking", "thinking": ""}
    if t == "tool_use":
        return {"type": "tool_use", "id": p["id"], "name": p["name"], "input": scrub(p.get("input", {}))}
    if t == "tool_result":
        c = p.get("content")
        return {"type": "tool_result", "tool_use_id": p["tool_use_id"], "is_error": p.get("is_error", False),
                "content": harness(c) if isinstance(c, str) else scrub(c) if not isinstance(c, list) else [scrub(x) if x.get("type") == "text" else {"type": x.get("type")} for x in c]}
    return {"type": t}

CODEX_EVENTS = {"user_message", "agent_message", "exec_command_end", "patch_apply_end", "task_started", "task_complete", "item_completed", "turn_aborted"}
CODEX_ITEMS = {"function_call", "custom_tool_call", "function_call_output", "custom_tool_call_output", "message"}
CODEX_KEEP = {"type", "name", "call_id", "id", "status", "turn_id", "phase", "timestamp", "exit_code", "success", "role", "duration", "source", "completed_at_ms", "started_at_ms", "thread_id"}

def cscrub(v, key=""):
    if key in CODEX_KEEP:
        return v
    if key == "arguments" and isinstance(v, str):
        try:
            return json.dumps(cscrub(json.loads(v)))
        except ValueError:
            return text(v)
    if key == "changes" and isinstance(v, dict):
        return {text(k): cscrub(x) for k, x in v.items()}
    if isinstance(v, str):
        return text(v)
    if isinstance(v, list):
        return [cscrub(x) for x in v]
    if isinstance(v, dict):
        return {k: cscrub(x, k) for k, x in v.items() if k not in ("stdout", "formatted_output", "last_agent_message", "raw_content", "summary_text", "encrypted_content")}
    return v

def codex(path, first, last):
    for i, line in enumerate(open(path, encoding="utf-8", errors="replace")):
        if not (first <= i < last or i == 0):
            continue
        r = json.loads(line)
        p = r.get("payload") if isinstance(r.get("payload"), dict) else {}
        if r.get("type") == "session_meta":
            print(json.dumps({"timestamp": r.get("timestamp"), "type": "session_meta", "payload": {"id": p.get("id"), "cwd": text(p.get("cwd") or "")}}))
            continue
        if not ((r.get("type") == "event_msg" and p.get("type") in CODEX_EVENTS) or
                (r.get("type") == "response_item" and p.get("type") in CODEX_ITEMS)):
            continue
        print(json.dumps({"timestamp": r.get("timestamp"), "type": r["type"], "payload": cscrub(p)}, ensure_ascii=False))

def main():
    if sys.argv[1] == "--codex":
        return codex(sys.argv[2], int(sys.argv[3]), int(sys.argv[4]))
    path, first, last = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
    for i, line in enumerate(open(path, encoding="utf-8", errors="replace")):
        if not first <= i < last:
            continue
        r = json.loads(line)
        if r.get("type") not in ("user", "assistant") or r.get("isSidechain"):
            continue
        m = r["message"]
        c = m.get("content")
        out = {k: r[k] for k in ("type", "uuid", "parentUuid", "timestamp", "cwd") if k in r}
        out["message"] = {"role": m["role"], "content": text(c) if isinstance(c, str) else [part(p) for p in c]}
        if m.get("stop_reason"):
            out["message"]["stop_reason"] = m["stop_reason"]
        if isinstance(r.get("toolUseResult"), (dict, list, str)):
            out["toolUseResult"] = scrub(r["toolUseResult"])
        print(json.dumps(out, ensure_ascii=False))

main()
