"""Claude Code hook handler for agent-hub: append one event line to the hub's spool.

Installed only for agents the hub launches, through `claude --settings <file>`
(see claude_hooks.py), as an async command hook, so it never delays or blocks
the agent and never returns a decision. Standard library only; it keeps a few
fields (no prompts, no tool output) and writes at most ~4 KB per event to
<spool>/<session_id>.jsonl, rotating a file past 1 MB.

    python3 -I claude_hook.py SPOOL_DIR < hook-input.json
"""
import hashlib
import json
import os
import re
import sys
import time

KEEP = ('hook_event_name', 'session_id', 'cwd', 'tool_name', 'tool_use_id', 'notification_type', 'reason', 'source',
        'permission_mode', 'stop_hook_active', 'is_interrupt')


def main():
    spool = sys.argv[1]
    raw = sys.stdin.buffer.read(1_000_000)
    try:
        event = json.loads(raw)
    except ValueError:
        return
    if not isinstance(event, dict) or not re.fullmatch(r'[0-9a-fA-F-]{36}', str(event.get('session_id', ''))):
        return
    line = {key: event[key] for key in KEEP if isinstance(event.get(key), (str, bool, int))}
    tool_input = event.get('tool_input')
    if tool_input is not None:
        # Enough to match a permission prompt to its logged tool_use, without storing the input.
        line['input_digest'] = hashlib.sha256(json.dumps(tool_input, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:24]
    if isinstance(event.get('message'), str):
        line['message'] = event['message'][:300]
    if isinstance(event.get('background_tasks'), list):
        line['background_tasks'] = len(event['background_tasks'])
    line.update(at=time.time(), pid=os.getppid(), pane=os.environ.get('TMUX_PANE', ''))
    path = os.path.join(spool, event['session_id'].lower() + '.jsonl')
    try:
        if os.path.getsize(path) > 1_000_000:
            os.replace(path, path + '.old')
    except OSError:
        pass
    data = (json.dumps(line, ensure_ascii=False)[:4000] + '\n').encode()
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)


if __name__ == '__main__':
    try:
        main()
    except Exception:
        pass  # a hook must never disturb the agent
