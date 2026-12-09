"""Background shells a Claude session started (Bash with run_in_background), read from its transcript.

A tool_use with run_in_background starts one; its tool_result names the task id and output file;
a later <task-notification> (or a TaskStop/KillShell call) ends it. Output is read only from
files under /tmp/claude-<uid>/, from the end, ANSI stripped."""

import json
import os
from pathlib import Path
import re

TAIL_LINES = 40
TAIL_BYTES = 8 * 1024
TRANSCRIPT_LIMIT = 32 * 1024 * 1024
ANSI = re.compile(r'\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]')
STARTED = re.compile(r'running in background with ID:\s*(\S+?)\.?\s+Output is being written to:\s*(\S+)')
NOTICE = re.compile(r'<task-notification>(.*?)</task-notification>', re.S)


def tag(body, name):
    found = re.search(rf'<{name}>(.*?)</{name}>', body, re.S)
    return found.group(1).strip() if found else ''


def text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return '\n'.join(text_of(item.get('text', item.get('content', ''))) if isinstance(item, dict) else str(item) for item in content)
    return ''


def allowed(path, uid=None):
    root = Path(f'/tmp/claude-{os.getuid() if uid is None else uid}')
    try:
        resolved = Path(path).resolve()
    except (OSError, ValueError):
        return False
    return resolved.is_relative_to(root.resolve()) and resolved != root.resolve()


def tail(path):
    """(last lines, size, mtime) of an output file, or None if it may not or cannot be read."""
    if not allowed(path):
        return None
    try:
        with open(path, 'rb') as handle:
            stat = os.fstat(handle.fileno())
            if stat.st_uid != os.getuid():
                return None
            handle.seek(max(0, stat.st_size - TAIL_BYTES))
            raw = handle.read(TAIL_BYTES)
    except OSError:
        return None
    text = ANSI.sub('', raw.decode('utf-8', 'replace')).replace('\r\n', '\n')
    lines = [line.rsplit('\r', 1)[-1] for line in text.split('\n')]
    if stat.st_size > TAIL_BYTES and len(lines) > 1:
        lines = lines[1:]  # the first line was cut
    if lines and lines[-1] == '':
        lines.pop()
    return '\n'.join(lines[-TAIL_LINES:]), stat.st_size, stat.st_mtime


def shells(transcript, read=True):
    """Background shells of one session, running first, then newest first."""
    if not transcript:
        return []
    try:
        with open(transcript, 'rb') as handle:
            size = os.fstat(handle.fileno()).st_size
            handle.seek(max(0, size - TRANSCRIPT_LIMIT))
            raw = handle.read()
    except OSError:
        return []
    calls, found, stops = {}, {}, []
    for line in raw.split(b'\n'):
        if b'background' not in line and b'task-notification' not in line and b'TaskStop' not in line and b'KillShell' not in line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        stamp = record.get('timestamp', '')
        message = record.get('message') or {}
        content = message.get('content') if isinstance(message, dict) else None
        if isinstance(content, str):
            content = [{'type': 'text', 'text': content}]
        for item in content if isinstance(content, list) else []:
            if not isinstance(item, dict):
                continue
            kind = item.get('type')
            if kind == 'tool_use':
                given = item.get('input') or {}
                if item.get('name') == 'Bash' and given.get('run_in_background'):
                    calls[item.get('id')] = {'command': str(given.get('command', '')), 'description': str(given.get('description', '')), 'started_at': stamp}
                elif item.get('name') in ('TaskStop', 'KillShell'):
                    stops.append(str(given.get('task_id') or given.get('shell_id') or ''))
            elif kind == 'tool_result' and item.get('tool_use_id') in calls:
                started = STARTED.search(text_of(item.get('content')))
                if started:
                    task = started.group(1)
                    found[task] = {'id': task, **calls[item['tool_use_id']], 'state': 'running',
                                   'output_path': started.group(2), 'ended_at': None}
            elif kind == 'text':
                for body in NOTICE.findall(item.get('text', '')):
                    task = tag(body, 'task-id')
                    if task in found:
                        status = tag(body, 'status').lower()
                        found[task]['state'] = status if status in ('completed', 'failed', 'killed') else 'completed'
                        found[task]['ended_at'] = stamp
                        code = re.search(r'exit code (-?\d+)', body) or re.search(r'<exit-code>(-?\d+)</exit-code>', body)
                        if code:
                            found[task]['exit_code'] = int(code.group(1))
    for task in stops:
        if task in found and found[task]['state'] == 'running':
            found[task]['state'] = 'killed'
    result = []
    for shell in found.values():
        output = tail(shell['output_path']) if read else None
        if output:
            shell.update({'tail': output[0], 'bytes': output[1], 'updated_at': output[2]})
        else:
            shell.update({'tail': '', 'bytes': 0, 'updated_at': None})
            if read and not allowed(shell['output_path']):
                shell['refused'] = True
        result.append(shell)
    result.sort(key=lambda shell: shell['started_at'] or '', reverse=True)
    result.sort(key=lambda shell: shell['state'] != 'running')
    return result


def running(transcript):
    """How many of the session's background shells are still going (transcript only, no output reads)."""
    return sum(shell['state'] == 'running' for shell in shells(transcript, read=False))
