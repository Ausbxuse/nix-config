"""Structured agent steps: ACP-shaped tool calls and plans from the agents' own records.

A step is one tool call, shaped like the Agent Client Protocol's ToolCall /
ToolCallUpdate (agent-client-protocol, Apache-2.0); see "Steps schema" in the
README. Steps are keyed by their native id (Claude `tool_use.id`, Codex
`call_id` / item id) and patched in place as results arrive, so a call with no
result yet is still running. The mapping rules follow valerie's
spikes/agent-ui (claude.rs, codex.rs), ported to Python and extended to Codex's
current `item_completed` rollouts and its app-server ThreadItems.

Everything here is a pure function of the records: no terminal text, no I/O.
State lives in the caller's plain dict (deep-copyable), under 'steps' (an
insertion-ordered dict id -> step), 'plan' and 'anchor' (the id of the last
prose message, so clients can interleave steps with messages).
"""
from datetime import datetime
import json
import re
import shlex

KINDS = ('read', 'edit', 'delete', 'move', 'search', 'execute', 'think', 'fetch', 'other')
# ACP statuses, plus three this hub adds for the state of a tool row.
STATUSES = ('pending', 'in_progress', 'completed', 'failed', 'pending_approval', 'denied', 'cancelled')
FINAL = frozenset(('completed', 'failed', 'denied', 'cancelled'))

OUTPUT_LINES = 12      # head + tail kept of a call's output (like Codex's exec cells)
OUTPUT_CHARS = 4000
DIFF_CHARS = 16_000    # per side of a diff, and for its unified patch
INPUT_CHARS = 2000     # rawInput, as JSON
TITLE_CHARS = 240
KEPT = 300             # steps remembered per log, before the preview's own cap
TURNS_KEPT = 64        # turns remembered per log (thinking time and token usage)


def _s(value, key):
    found = value.get(key) if isinstance(value, dict) else None
    return found if isinstance(found, str) else ''


def clip(text, lines=OUTPUT_LINES, chars=OUTPUT_CHARS):
    """Head and tail of long output, with the dropped count in the middle."""
    if not isinstance(text, str):
        return ''
    rows = text.splitlines()
    if len(rows) > lines:
        half = lines // 2
        text = '\n'.join(rows[:half] + [f'… {len(rows) - lines} more lines'] + rows[-half:])
    if len(text) > chars:
        text = text[:chars // 2] + '\n…\n' + text[-chars // 2:]
    return text


def _cut(text, limit):
    return text if len(text) <= limit else text[:limit]


def bounded(value, limit=INPUT_CHARS):
    """rawInput small enough for every packet: long strings are cut, never the structure's keys."""
    try:
        if len(json.dumps(value, ensure_ascii=False)) <= limit:
            return value
    except (TypeError, ValueError):
        return None
    if isinstance(value, dict):
        each = max(80, limit // max(1, len(value)))
        out = {k: (_cut(v, each) + '…' if isinstance(v, str) and len(v) > each else
                   bounded(v, each) if isinstance(v, (dict, list)) else v) for k, v in list(value.items())[:24]}
        return out if len(json.dumps(out, ensure_ascii=False)) <= limit * 2 else {'summary': _cut(json.dumps(value, ensure_ascii=False), limit) + '…'}
    if isinstance(value, list):
        return {'summary': _cut(json.dumps(value, ensure_ascii=False), limit) + '…', 'items': len(value)}
    if isinstance(value, str):
        return _cut(value, limit) + '…'
    return value


def text_content(text):
    text = clip(text)
    return [{'type': 'content', 'content': {'type': 'text', 'text': text}}] if text.strip() else []


def diff_item(path, new_text, old_text=None, patch=None, **meta):
    item = {'type': 'diff', 'path': path or '', 'oldText': old_text, 'newText': new_text or ''}
    truncated = False
    for key in ('oldText', 'newText'):
        if isinstance(item[key], str) and len(item[key]) > DIFF_CHARS:
            item[key], truncated = item[key][:DIFF_CHARS], True
    if patch:
        if len(patch) > DIFF_CHARS:
            patch, truncated = patch[:DIFF_CHARS], True
        item['patch'] = patch
    if truncated:
        item['truncated'] = True
    item.update({key: value for key, value in meta.items() if value is not None})
    return item


def patch_counts(patch):
    added = removed = 0
    for line in (patch or '').splitlines():
        if line.startswith('+') and not line.startswith('+++'):
            added += 1
        elif line.startswith('-') and not line.startswith('---'):
            removed += 1
    return added, removed


def hunks_patch(path, hunks):
    """Claude's structuredPatch [{oldStart, oldLines, newStart, newLines, lines}] as a unified diff."""
    out = [f'--- a/{path.lstrip("/")}', f'+++ b/{path.lstrip("/")}']
    for hunk in hunks if isinstance(hunks, list) else []:
        if not isinstance(hunk, dict):
            continue
        out.append(f"@@ -{hunk.get('oldStart', 0)},{hunk.get('oldLines', 0)} +{hunk.get('newStart', 0)},{hunk.get('newLines', 0)} @@")
        out.extend(line for line in hunk.get('lines', []) if isinstance(line, str))
    return '\n'.join(out) + '\n' if len(out) > 2 else ''


def patch_sides(patch):
    """A unified diff's (first old line, old text, new text) over all its hunks, for ACP's oldText/newText."""
    first, old, new = None, [], []
    for line in (patch or '').splitlines():
        if line.startswith('@@'):
            found = re.match(r'@@ -(\d+)', line)
            if found and first is None:
                first = int(found[1])
            continue
        if line.startswith(('---', '+++')):
            continue
        tag, body = line[:1], line[1:]
        if tag == '-':
            old.append(body)
        elif tag == '+':
            new.append(body)
        elif tag in (' ', ''):
            old.append(body)
            new.append(body)
    return first, '\n'.join(old) + ('\n' if old else ''), '\n'.join(new) + ('\n' if new else '')


# ---------------------------------------------------------------- state


def upsert(state, identity, created='', **fields):
    """Create a step, or patch the fields an update carries (ACP's tool_call_update rule).

    An update's content replaces the step's, but a result with no diffs keeps the
    diffs the call was announced with. _meta merges. A final status is not
    reopened by a late, weaker event.
    """
    if not isinstance(identity, str) or not identity:
        return None
    steps = state.setdefault('steps', {})
    step = steps.get(identity)
    if step is None:
        step = {'id': identity, 'toolCallId': identity, 'title': '', 'kind': 'other', 'status': 'in_progress',
                'locations': [], 'content': [], 'after': state.get('anchor', ''), 'created': created or ''}
        steps[identity] = step
        while len(steps) > KEPT:
            steps.pop(next(iter(steps)))
    for key, value in fields.items():
        if value is None:
            continue
        if key == 'content':
            diffs = [item for item in step['content'] if item.get('type') == 'diff']
            step['content'] = list(value) if any(item.get('type') == 'diff' for item in value) else diffs + list(value)
        elif key == '_meta':
            step['_meta'] = {**step.get('_meta', {}), **value}
        elif key == 'status':
            if step['status'] in FINAL and value not in FINAL:
                continue
            step['status'] = value
        elif key == 'title':
            step['title'] = _cut(value, TITLE_CHARS)
        else:
            step[key] = value
    if 'updated' not in fields and created:
        step['updated'] = created
    return step


def set_plan(state, entries, source, at='', explanation=None):
    plan = []
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        content = _s(entry, 'content') or _s(entry, 'step')
        status = {'inProgress': 'in_progress', 'in-progress': 'in_progress'}.get(_s(entry, 'status'), _s(entry, 'status'))
        if content:
            plan.append({'content': _cut(content, 600), 'status': status if status in ('pending', 'in_progress', 'completed') else 'pending',
                         **({'activeForm': _cut(entry['activeForm'], 600)} if _s(entry, 'activeForm') else {})})
    state['plan'] = {'entries': plan[:64], 'source': source, 'updated': at or '',
                     **({'explanation': _cut(explanation, 1200)} if isinstance(explanation, str) and explanation else {})}


def settle(state, status, created=''):
    """Calls still open when their turn ends: interrupted ones are cancelled."""
    for step in state.get('steps', {}).values():
        if (step.get('_meta') or {}).get('subagent', {}).get('state') == 'running':
            continue  # a background subagent outlives its turn; its <task-notification> ends it
        if step['status'] in ('pending', 'in_progress', 'pending_approval'):
            step['status'] = status
            if created:
                step['updated'] = created


def view(state, after_ids=None, limit=60, byte_limit=512_000):
    """The newest steps, oldest first. With [after_ids], only those anchored at one of
    those messages (or at none, when [after_ids] contains ''), so a preview that stops
    at its matched message never shows steps from after it."""
    steps = [step for step in state.get('steps', {}).values() if after_ids is None or step.get('after', '') in after_ids]
    steps = steps[-limit:]
    # Each step is encoded once: the list's length is theirs plus its brackets and ", " between
    # them (re-encoding the whole list after each drop was a twentieth of the hub's time).
    sizes = [len(json.dumps(step, ensure_ascii=False)) for step in steps]
    total = sum(sizes) + 2 * len(sizes)
    while len(steps) > 1 and total > byte_limit:
        steps.pop(0)
        total -= sizes.pop(0) + 2
    return [dict(step) for step in steps]


# ---------------------------------------------------------------- Claude Code JSONL


CLAUDE_KIND = {'Read': 'read', 'NotebookRead': 'read', 'Edit': 'edit', 'MultiEdit': 'edit', 'Write': 'edit', 'NotebookEdit': 'edit',
               'Bash': 'execute', 'BashOutput': 'execute', 'KillShell': 'execute', 'Monitor': 'execute',
               'Grep': 'search', 'Glob': 'search', 'LS': 'search', 'ToolSearch': 'search',
               'WebFetch': 'fetch', 'WebSearch': 'fetch', 'Task': 'think', 'Agent': 'think', 'ExitPlanMode': 'think'}

DENIALS = (
    (re.compile(r"^The user doesn't want to (?:proceed with|take) this", re.I), 'denied', 'user'),
    (re.compile(r'^Permission (?:for this|to use) .*? (?:was |has been )?denied by (?:the )?Claude Code auto mode', re.I), 'denied', 'classifier'),
    (re.compile(r'^Permission (?:for this|to use) .*? (?:was |has been )?denied', re.I), 'denied', 'rule'),
    (re.compile(r'^\[Request interrupted by user', re.I), 'cancelled', 'interrupted'),
)


def claude_call(name, data):
    """(title, kind, locations, content) of a tool_use, like claude-agent-acp's reporters."""
    path = _s(data, 'file_path') or _s(data, 'notebook_path') or _s(data, 'path')
    locations = [{'path': path}] if path and name not in ('Grep', 'Glob', 'Bash') else []
    content = []
    if name == 'Bash':
        command = _s(data, 'command')
        title = command.strip().splitlines()[0] if command.strip() else name
    elif name == 'Read':
        title = f'Read {path}' if path else 'Read'
        if isinstance(data.get('offset'), int) and locations:
            locations[0]['line'] = data['offset']
    elif name in ('Edit', 'MultiEdit'):
        title = f'Edit {path}' if path else 'Edit'
        edits = data.get('edits') if isinstance(data.get('edits'), list) else [data]
        content = [diff_item(path, _s(edit, 'new_string'), _s(edit, 'old_string')) for edit in edits if isinstance(edit, dict)]
    elif name == 'Write':
        title = f'Write {path}' if path else 'Write'
        content = [diff_item(path, _s(data, 'content'))]
    elif name == 'Grep':
        title = ' '.join(part for part in ('grep', _s(data, 'pattern'), _s(data, 'path')) if part)
    elif name == 'Glob':
        title = f"Find {_s(data, 'pattern')}".strip()
    elif name == 'WebFetch':
        title = f"Fetch {_s(data, 'url')}".strip()
    elif name == 'WebSearch':
        title = f"Search the web: {_s(data, 'query')}"
    elif name in ('Task', 'Agent'):
        title = _s(data, 'description') or name
    elif name == 'AskUserQuestion':
        questions = data.get('questions') if isinstance(data.get('questions'), list) else []
        title = _s(questions[0], 'question') if questions and isinstance(questions[0], dict) else 'Question'
    elif name.startswith('mcp__'):
        parts = name.split('__')
        title = f"{parts[1]}: {'__'.join(parts[2:])}" if len(parts) > 2 else name
    else:
        title = name
    return (title or name), CLAUDE_KIND.get(name, 'other'), locations, content


def claude_text(part):
    content = part.get('content')
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return '\n'.join(item['text'] for item in content if isinstance(item, dict) and isinstance(item.get('text'), str))
    return ''


def claude_record(record, state):
    """One Claude Code session record: tool_use opens a step, tool_result settles it."""
    if not isinstance(record, dict) or record.get('isSidechain') or record.get('isMeta'):
        return
    message = record.get('message')
    if not isinstance(message, dict):
        return
    at = record.get('timestamp') if isinstance(record.get('timestamp'), str) else ''
    claude_turn(record, message, state, at)
    if not isinstance(message.get('content'), list):
        return
    role = message.get('role')
    for part in message['content']:
        if not isinstance(part, dict):
            continue
        kind = part.get('type')
        if role == 'assistant' and kind == 'tool_use':
            name, data = _s(part, 'name'), part.get('input') if isinstance(part.get('input'), dict) else {}
            if name == 'TodoWrite':
                set_plan(state, data.get('todos'), 'claude', at)
                state.setdefault('plan_calls', []).append(_s(part, 'id'))
                del state['plan_calls'][:-32]
                continue
            title, step_kind, locations, content = claude_call(name, data)
            upsert(state, _s(part, 'id'), at, title=title, kind=step_kind, status='in_progress', locations=locations,
                   content=content, rawInput=bounded(data), _meta={'tool': name, 'source': 'claude'})
        elif role == 'user' and kind == 'tool_result':
            identity = _s(part, 'tool_use_id')
            if not identity or identity in state.get('plan_calls', ()) or identity not in state.get('steps', {}):
                continue
            claude_result(state, identity, part, record.get('toolUseResult'), at)
        elif role == 'user' and kind == 'text' and re.match(r'^\[Request interrupted by user', _s(part, 'text')):
            settle(state, 'cancelled', at)


def claude_result(state, identity, part, extra, at):
    text = claude_text(part)
    failed = part.get('is_error') is True
    status, meta = ('failed' if failed else 'completed'), {}
    if failed:
        for pattern, verdict, why in DENIALS:
            if pattern.search(text.strip()):
                status, meta['denial'] = verdict, why
                break
    content, fields = [], {}
    extra = extra if isinstance(extra, dict) else {}
    patches = []
    if isinstance(extra.get('structuredPatch'), list) and extra['structuredPatch']:
        patches.append((_s(extra, 'filePath'), extra['structuredPatch'], extra))
    elif _s(extra, 'type') == 'create' and isinstance(extra.get('content'), str) and _s(extra, 'filePath'):
        # A new file has no hunks in the log: the whole file is the patch.
        rows = extra['content'].splitlines()
        patches.append((extra['filePath'], [{'oldStart': 0, 'oldLines': 0, 'newStart': 1, 'newLines': len(rows),
                                            'lines': ['+' + row for row in rows]}], extra))
    for changed in (extra.get('bashEditDiff') or {}).get('files', []) if isinstance(extra.get('bashEditDiff'), dict) else []:
        if isinstance(changed, dict) and isinstance(changed.get('hunks'), list):
            patches.append((_s(changed, 'filePath'), changed['hunks'], changed))
    if patches and not failed:
        step = state['steps'][identity]
        announced = [item for item in step['content'] if item.get('type') == 'diff']
        added = removed = 0
        for index, (path, hunks, source) in enumerate(patches):
            patch = hunks_patch(path, hunks)
            a, r = patch_counts(patch)
            added, removed = added + a, removed + r
            first = (hunks[0].get('newStart') or hunks[0].get('oldStart') or 1) if isinstance(hunks[0], dict) else None
            if index < len(announced) and announced[index].get('path') == path:
                content.append({**announced[index], 'patch': _cut(patch, DIFF_CHARS), 'line': first})
            elif source.get('type') == 'create' and _s(source, 'content'):
                content.append(diff_item(path, _s(source, 'content'), None, patch, line=1))
            else:
                _, old, new = patch_sides(patch)
                content.append(diff_item(path, new, old, patch, line=first))
        content.extend(announced[len(patches):])
        head = patches[0][1][0] if isinstance(patches[0][1][0], dict) else {}
        fields['locations'] = [{'path': patches[0][0], 'line': head.get('newStart') or head.get('oldStart') or 1}]
        meta.update(added=added, removed=removed)
    else:
        output = text
        if isinstance(extra.get('stdout'), str) and (extra.get('stdout') or extra.get('stderr')):
            output = extra['stdout'] + (('\n' if extra['stdout'] else '') + extra['stderr'] if _s(extra, 'stderr') else '')
        content = text_content(output)
        meta['lines'] = len(output.splitlines())
        if _s(extra, 'returnCodeInterpretation'):
            meta['exit'] = extra['returnCodeInterpretation']
        if extra.get('interrupted') is True:
            status, meta['denial'] = 'cancelled', 'interrupted'
        exit_code = re.match(r'^Exit code (\d+)', text) if failed else None
        if exit_code:
            meta['exit'] = int(exit_code[1])
        if extra.get('backgroundTaskId'):
            meta['background'] = True
    sub = subagent_result(state['steps'][identity], extra, failed)
    if sub:
        meta['subagent'] = sub
        if sub['state'] == 'running':
            status, content = 'in_progress', []
    upsert(state, identity, at, status=status, content=content, _meta=meta, updated=at, **fields)
    if not failed:
        subagent_resumed(state, state['steps'][identity], extra, text, at)


# ---------------------------------------------------------------- Claude Code subagents
#
# An Agent/Task step carries _meta.subagent = {id, type, state, tools, tokens, ms,
# activity, recent[{title, kind, status}]}: the tool_result's totals for a subagent run
# in the foreground; for a background one (status async_launched) the step stays
# in_progress until its <task-notification>, and its own log
# (<session>/subagents/agent-<id>.jsonl) gives the running count and the newest call.

SUB_RECENT = 8
NOTICE = re.compile(r'<task-notification>(.*?)</task-notification>', re.S)


def _tag(text, name):
    found = re.search(f'<{name}>(.*?)</{name}>', text, re.S)
    return found.group(1).strip() if found else ''


def _int(value):
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def subagent_result(step, extra, failed):
    if (step.get('_meta') or {}).get('tool') not in ('Agent', 'Task'):
        return None
    raw = step.get('rawInput') if isinstance(step.get('rawInput'), dict) else {}
    old = (step.get('_meta') or {}).get('subagent', {})
    launched = _s(extra, 'status') == 'async_launched'
    sub = {**old, 'id': _s(extra, 'agentId') or old.get('id', ''),
           'type': _s(extra, 'agentType') or _s(raw, 'subagent_type') or old.get('type', ''),
           'state': 'failed' if failed else 'running' if launched else 'completed'}
    for key, field in (('tools', 'totalToolUseCount'), ('tokens', 'totalTokens'), ('ms', 'totalDurationMs')):
        if _int(extra.get(field)) is not None:
            sub[key] = extra[field]
    return sub


def subagent_resumed(state, step, extra, text, at=''):
    """A SendMessage to a subagent that handed back resumes it ("Resuming agent …",
    or queued for its next tool round): its Agent/Task step runs again, its log is
    followed again (tools, todos, activity), until its next <task-notification>."""
    if (step.get('_meta') or {}).get('tool') != 'SendMessage' or extra.get('success') is False or '"success":false' in text:
        return
    raw = step.get('rawInput') if isinstance(step.get('rawInput'), dict) else {}
    target = _s(extra, 'resumedAgentId') or _s(extra, 'revivedAgentId') or _s(raw, 'to')
    if not target:
        return
    for other in state.get('steps', {}).values():
        meta = other.get('_meta') or {}
        sub = meta.get('subagent') or {}
        if meta.get('tool') in ('Agent', 'Task') and sub.get('id') == target and sub.get('state') in ('completed', 'failed'):
            other['_meta']['subagent'] = {**sub, 'state': 'running', 'activity': ''}
            other['status'], other['content'] = 'in_progress', []
            if at:
                other['updated'] = at


def claude_notice(text, state, at=''):
    """A background subagent's <task-notification>: settle its step with the totals."""
    if '<task-notification>' not in text:
        return
    steps = state.get('steps', {})
    for body in NOTICE.findall(text):
        step = steps.get(_tag(body, 'tool-use-id'))
        if not step:
            # some notices carry only the task id (the agent's id from its launch)
            ids = set(re.findall(r'<task-id>(.*?)</task-id>', body))
            step = next((s for s in steps.values()
                         if (s.get('_meta') or {}).get('tool') in ('Agent', 'Task')
                         and (s.get('_meta') or {}).get('subagent', {}).get('id') in ids), None)
        if not step or (step.get('_meta') or {}).get('tool') not in ('Agent', 'Task'):
            continue
        verdict = _tag(body, 'status')
        state_ = 'completed' if verdict in ('completed', 'stopped') else 'failed'
        sub = {**step['_meta'].get('subagent', {}), 'state': state_, 'activity': ''}
        usage = _tag(body, 'usage')
        for key, name in (('tokens', 'subagent_tokens'), ('tools', 'tool_uses'), ('ms', 'duration_ms')):
            if _tag(usage, name).isdigit():
                sub[key] = int(_tag(usage, name))
        step['_meta']['subagent'] = sub
        step['status'] = 'completed' if state_ == 'completed' else 'failed'
        step['content'] = text_content(_tag(body, 'result') or _tag(body, 'summary'))
        if at:
            step['updated'] = at


def claude_subagent_log(step, lines):
    """Fold the newest records of a running subagent's own log into its step."""
    sub = step['_meta']['subagent']
    calls, done, todos = [], set(), None
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        message = record.get('message') if isinstance(record, dict) else None
        if not isinstance(message, dict) or not isinstance(message.get('content'), list):
            continue
        for part in message['content']:
            if not isinstance(part, dict):
                continue
            if part.get('type') == 'tool_use':
                data = part.get('input') if isinstance(part.get('input'), dict) else {}
                if _s(part, 'name') == 'TodoWrite' and isinstance(data.get('todos'), list):
                    todos = data['todos']
                title, kind, _, _ = claude_call(_s(part, 'name'), data)
                calls.append({'id': _s(part, 'id'), 'title': _cut(title, TITLE_CHARS), 'kind': kind})
            elif part.get('type') == 'tool_result':
                done.add((_s(part, 'tool_use_id'), part.get('is_error') is True))
    finished = {identity: failed for identity, failed in done}
    recent = [{'title': c['title'], 'kind': c['kind'],
               'status': 'in_progress' if c['id'] not in finished else 'failed' if finished[c['id']] else 'completed'}
              for c in calls[-SUB_RECENT:]]
    sub.update(tools=len(calls), recent=recent, activity=recent[-1]['title'] if recent else '')
    if todos is not None:  # its newest TodoWrite; none in this window keeps what an earlier read found
        sub.update(subagent_todos(todos))


def subagent_todos(todos):
    """A subagent's own todo list as progress: {todo_done, todo_total, todo_current}."""
    state = {'steps': {}}
    set_plan(state, todos, 'claude')
    entries = state['plan']['entries']
    doing = next((e for e in entries if e['status'] == 'in_progress'), None)
    return {'todo_done': sum(e['status'] == 'completed' for e in entries), 'todo_total': len(entries),
            'todo_current': _cut(doing.get('activeForm') or doing['content'], TITLE_CHARS) if doing else ''}


# ---------------------------------------------------------------- Codex: rollouts and app-server items


EXEC_TOOLS = ('exec_command', 'shell', 'shell_command', 'local_shell', 'container.exec')
PLAN_CALL = re.compile(r'tools\.update_plan\s*\(')
PLAN_ROW = re.compile(r'''step\s*:\s*("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')\s*,\s*status\s*:\s*["'](\w+)["']''')


def shell_title(command):
    """The script inside `zsh -lc '…'`, first line only; argv lists or a joined string."""
    if isinstance(command, list):
        argv = [part for part in command if isinstance(part, str)]
    elif isinstance(command, str):
        try:
            argv = shlex.split(command)
        except ValueError:
            argv = [command]
    else:
        argv = []
    if len(argv) >= 3 and re.search(r'(?:^|/)(?:ba|z|da)?sh$', argv[0]) and argv[1] in ('-c', '-lc', '-l'):
        script = argv[-1]
    else:
        script = ' '.join(argv)
    return (script.strip().splitlines() or [''])[0]


def codex_actions(actions):
    """Codex's own read/list/search classification (parsed_cmd / commandActions) as a title and kind."""
    if not isinstance(actions, list) or not actions:
        return None, None
    words, kinds = [], set()
    for action in actions:
        kind = {'list_files': 'listFiles'}.get(_s(action, 'type'), _s(action, 'type'))
        if kind == 'read':
            words.append(f"Read {_s(action, 'name') or _s(action, 'path')}".strip()); kinds.add('read')
        elif kind == 'listFiles':
            words.append(f"List {_s(action, 'path') or '.'}"); kinds.add('search')
        elif kind == 'search':
            words.append(' '.join(part for part in ('Search', _s(action, 'query'), _s(action, 'path') and 'in ' + _s(action, 'path')) if part)); kinds.add('search')
        else:
            return None, None
    return ', '.join(words), ('read' if kinds == {'read'} else 'search')


def output_text(output):
    """A function_call_output: a JSON {output, metadata{exit_code}} or Codex's text header."""
    exit_code, body = None, output if isinstance(output, str) else ''
    if isinstance(output, dict):
        body = _s(output, 'content') or _s(output, 'output')
    try:
        parsed = json.loads(body) if body.startswith('{') else None
    except ValueError:
        parsed = None
    if isinstance(parsed, dict) and isinstance(parsed.get('output'), str):
        body = parsed['output']
        code = (parsed.get('metadata') or {}).get('exit_code') if isinstance(parsed.get('metadata'), dict) else None
        exit_code = code if isinstance(code, int) else None
    found = re.search(r'^Process exited with code (-?\d+)', body, re.M) or re.search(r'^Exit code: (-?\d+)', body, re.M)
    if found:
        exit_code = int(found[1])
    running = bool(re.search(r'^Process running with session ID', body, re.M))
    if 'Output:\n' in body and (found or running):
        body = body.split('Output:\n', 1)[1]
    return exit_code, body, running


def codex_changes(changes):
    """FileChange changes, as rollouts ({path: {type, unified_diff|content, move_path}}) or
    app-server items ([{path, kind{type, move_path}, diff}]), to diff items."""
    rows = []
    if isinstance(changes, dict):
        for path, change in changes.items():
            if isinstance(change, dict):
                rows.append((path, _s(change, 'type'), _s(change, 'unified_diff') or _s(change, 'diff'), _s(change, 'content'), _s(change, 'move_path')))
    elif isinstance(changes, list):
        for change in changes:
            if isinstance(change, dict):
                kind = change.get('kind') if isinstance(change.get('kind'), dict) else {}
                rows.append((_s(change, 'path'), _s(kind, 'type') or _s(change, 'kind'), _s(change, 'diff'), '', _s(kind, 'move_path')))
    content, locations, kinds, added, removed = [], [], set(), 0, 0
    for path, kind, patch, whole, moved in rows[:60]:
        kinds.add(kind)
        # The app-server sends a new (or deleted) file's whole text as its "diff".
        if kind in ('add', 'delete') and patch and not re.match(r'(?:@@|---|diff )', patch):
            whole, patch = whole or patch, ''
        if kind == 'delete' and whole and not patch:
            patch = ''.join('-' + line + '\n' for line in whole.splitlines())
        if kind == 'add' and not patch:
            patch = ''.join('+' + line + '\n' for line in whole.splitlines())
        a, r = patch_counts(patch)
        added, removed = added + a, removed + r
        if kind == 'add':
            new = whole or patch_sides(patch)[2]
            content.append(diff_item(path, new, None, patch, line=1))
            locations.append({'path': path, 'line': 1})
        elif kind == 'delete':
            content.append(diff_item(path, '', patch_sides(patch)[1] or whole or None, patch))
            locations.append({'path': path})
        else:
            first, old, new = patch_sides(patch)
            content.append(diff_item(moved or path, new, old, patch, line=first, **({'movedFrom': path} if moved else {})))
            locations.append({'path': moved or path, **({'line': first} if first else {})})
    names = ', '.join(path.rsplit('/', 1)[-1] for path, *_ in rows[:6]) + (f' +{len(rows) - 6}' if len(rows) > 6 else '')
    kind = 'delete' if kinds == {'delete'} else 'move' if any(row[4] for row in rows) and kinds == {'update'} and all(not row[2] for row in rows) else 'edit'
    return content, locations, {'added': added, 'removed': removed, 'files': len(rows)}, kind, names


STATUS = {'inProgress': 'in_progress', 'in_progress': 'in_progress', 'completed': 'completed', 'failed': 'failed',
          'declined': 'denied', 'denied': 'denied', 'interrupted': 'cancelled', 'cancelled': 'cancelled', 'pending': 'pending'}


def codex_item(item):
    """A Codex item (rollout `item_completed` TurnItem, snake_case PascalCase types, or an
    app-server ThreadItem, camelCase) as (id, fields), or None for prose/reasoning."""
    if not isinstance(item, dict) or not _s(item, 'id'):
        return None
    kind = _s(item, 'type')
    kind = kind[:1].lower() + kind[1:]
    status = STATUS.get(_s(item, 'status'), 'completed' if 'status' not in item else 'in_progress')
    meta = {'source': 'codex', 'item': kind}
    if kind == 'commandExecution':
        command = item.get('command')
        title, step_kind = codex_actions(item.get('commandActions', item.get('parsed_cmd')))
        output = item.get('aggregatedOutput', item.get('aggregated_output'))
        code = item.get('exitCode', item.get('exit_code'))
        if isinstance(code, int):
            meta['exit'] = code
            if code != 0 and status == 'completed':
                status = 'failed'
        if isinstance(output, str):
            meta['lines'] = len(output.splitlines())
        duration = item.get('durationMs')
        if not isinstance(duration, int) and isinstance(item.get('duration'), dict):
            duration = int(item['duration'].get('secs', 0) * 1000 + item['duration'].get('nanos', 0) / 1e6)
        if isinstance(duration, int):
            meta['durationMs'] = duration
        return item['id'], dict(title=title or shell_title(command) or 'Command', kind=step_kind or 'execute', status=status,
                                content=text_content(output) if isinstance(output, str) else None,
                                rawInput=bounded({'command': command, 'cwd': item.get('cwd')}), _meta=meta)
    if kind == 'fileChange':
        content, locations, counts, step_kind, names = codex_changes(item.get('changes'))
        return item['id'], dict(title=f'Edit {names}' if names else 'Edit', kind=step_kind, status=status, content=content,
                                locations=locations, _meta={**meta, **counts})
    if kind == 'mcpToolCall':
        result, error = item.get('result'), item.get('error')
        text = error.get('message') if isinstance(error, dict) else error if isinstance(error, str) else ''
        if not text and isinstance(result, dict):
            text = '\n'.join(_s(part, 'text') for part in result.get('content', []) if isinstance(part, dict))
        return item['id'], dict(title=f"{_s(item, 'server')}: {_s(item, 'tool')}", kind='other', status='failed' if error else status,
                                content=text_content(text), rawInput=bounded(item.get('arguments')), _meta=meta)
    if kind == 'dynamicToolCall':
        return item['id'], dict(title=_s(item, 'tool') or 'Tool', kind='other', status=status,
                                rawInput=bounded(item.get('arguments')), _meta=meta)
    if kind in ('webSearch', 'extension') and (_s(item, 'query') or kind == 'webSearch'):
        return item['id'], dict(title=f"Search the web: {_s(item, 'query')}", kind='fetch', status=status, _meta=meta)
    if kind == 'imageView':
        return item['id'], dict(title=f"View {_s(item, 'path')}", kind='read', status=status,
                                locations=[{'path': _s(item, 'path')}] if _s(item, 'path') else [], _meta=meta)
    if kind == 'collabAgentToolCall':
        return item['id'], dict(title=f"{_s(item, 'tool') or 'agent'}: {_cut(_s(item, 'prompt'), 120)}".rstrip(': '), kind='think',
                                status=status, _meta=meta)
    return None


def plan_from_code(source):
    """Plan rows inside a code-mode `exec` script's `tools.update_plan({plan:[{step:"…",status:"…"}]})`.
    It is JavaScript, not JSON: only quoted step/status pairs are read."""
    found = PLAN_CALL.search(source or '')
    if not found:
        return None
    rows = []
    for literal, status in PLAN_ROW.findall(source[found.end():]):
        try:
            text = json.loads(literal) if literal.startswith('"') else literal[1:-1]
        except ValueError:
            text = literal[1:-1]
        rows.append({'step': text, 'status': status})
    return rows or None


def codex_record(record, state):
    """One rollout record (old function_call/patch_apply_end format and the current item_completed one)."""
    if not isinstance(record, dict) or not isinstance(record.get('payload'), dict):
        return
    kind, payload = record.get('type'), record['payload']
    event = payload.get('type')
    at = record.get('timestamp') if isinstance(record.get('timestamp'), str) else ''
    codex_turn(kind, event, payload, state, at)
    if kind == 'response_item' and event in ('function_call', 'custom_tool_call'):
        name, identity = _s(payload, 'name'), _s(payload, 'call_id')
        raw = payload.get('arguments') if event == 'function_call' else payload.get('input')
        try:
            data = json.loads(raw) if isinstance(raw, str) and event == 'function_call' else raw
        except ValueError:
            data = raw
        if name == 'update_plan' and isinstance(data, dict):
            set_plan(state, data.get('plan'), 'codex', at, data.get('explanation'))
            state.setdefault('plan_calls', []).append(identity)
            del state['plan_calls'][:-32]
        elif name == 'exec' and event == 'custom_tool_call':
            # Code mode: the script's own tool calls arrive as item_completed records.
            rows = plan_from_code(raw if isinstance(raw, str) else '')
            if rows:
                set_plan(state, rows, 'codex', at)
        elif name in EXEC_TOOLS:
            command = data.get('cmd') or data.get('command') if isinstance(data, dict) else raw
            upsert(state, identity, at, title=shell_title(command) or name, kind='execute', status='in_progress',
                   rawInput=bounded(data), _meta={'tool': name, 'source': 'codex'})
        elif name == 'apply_patch':
            patch = raw if isinstance(raw, str) and event == 'custom_tool_call' else _s(data, 'input')
            files = re.findall(r'^\*\*\* (?:Update|Add|Delete) File: (.+)$', patch or '', re.M)
            upsert(state, identity, at, title='Edit ' + ', '.join(path.rsplit('/', 1)[-1] for path in files) if files else 'Edit',
                   kind='edit', status='in_progress', locations=[{'path': path} for path in files[:20]],
                   _meta={'tool': name, 'source': 'codex'})
        elif name in ('write_stdin', 'wait', 'sleep'):
            return  # plumbing of a call already shown
        elif identity:
            title = 'Question' if name.startswith('request_user_input') else name
            upsert(state, identity, at, title=title, kind='think' if name in ('spawn_agent', 'send_message', 'wait_agent', 'followup_task') else 'other',
                   status='in_progress', rawInput=bounded(data), _meta={'tool': name, 'source': 'codex'})
    elif kind == 'response_item' and event in ('function_call_output', 'custom_tool_call_output'):
        identity = _s(payload, 'call_id')
        step = state.get('steps', {}).get(identity)
        if not step or step['status'] in FINAL:
            return
        exit_code, body, running = output_text(payload.get('output'))
        if step['kind'] == 'edit' and step.get('_meta', {}).get('tool') == 'apply_patch':
            status = 'failed' if exit_code not in (None, 0) else 'completed'
            upsert(state, identity, at, status=status, _meta={'exit': exit_code} if exit_code is not None else {}, updated=at)
            return
        meta = {'lines': len(body.splitlines())}
        if exit_code is not None:
            meta['exit'] = exit_code
        if running:
            meta['background'] = True
        upsert(state, identity, at, status='in_progress' if running else 'failed' if exit_code not in (None, 0) else 'completed',
               content=text_content(body), _meta=meta, updated=at)
    elif kind == 'event_msg' and event == 'exec_command_end':
        identity = _s(payload, 'call_id')
        if identity not in state.get('steps', {}):
            return
        title, step_kind = codex_actions(payload.get('parsed_cmd'))
        output = _s(payload, 'aggregated_output') or _s(payload, 'formatted_output')
        code = payload.get('exit_code')
        upsert(state, identity, at, title=title, kind=step_kind, status='completed' if code == 0 else 'failed',
               content=text_content(output), _meta={'exit': code, 'lines': len(output.splitlines())}, updated=at)
    elif kind == 'event_msg' and event == 'patch_apply_end':
        identity = _s(payload, 'call_id')
        content, locations, counts, step_kind, names = codex_changes(payload.get('changes'))
        upsert(state, identity, at, title=f'Edit {names}' if names else 'Edit', kind=step_kind,
               status='failed' if payload.get('success') is False else 'completed', content=content, locations=locations,
               _meta={**counts, 'source': 'codex'}, updated=at)
    elif kind == 'event_msg' and event == 'item_completed':
        mapped = codex_item(payload.get('item'))
        if mapped:
            identity, fields = mapped
            upsert(state, identity, at, updated=at, **fields)
    elif kind == 'event_msg' and event == 'turn_aborted':
        settle(state, 'cancelled', at)


# ---------------------------------------------------------------- turns: thinking time and token usage


def _when(stamp):
    """An ISO 8601 timestamp as epoch seconds, or None."""
    if not isinstance(stamp, str) or not stamp:
        return None
    try:
        return datetime.fromisoformat(stamp.replace('Z', '+00:00')).timestamp()
    except ValueError:
        return None


def _gap_ms(start, end):
    a, b = _when(start), _when(end)
    return max(0, round((b - a) * 1000)) if a is not None and b is not None else None


def _tokens(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def open_turn(state, identity, at):
    """A new turn (a prompt, or Codex's task_started); the previous one keeps only its totals."""
    turns = state.setdefault('turns', [])
    for turn in turns[-1:]:
        for key in [key for key in turn if key.startswith('_')]:
            del turn[key]
    turns.append({'id': identity if isinstance(identity, str) else '', 'user': '', 'started': at or '', 'updated': at or ''})
    del turns[:-TURNS_KEPT]
    return turns[-1]


def claim_turn(state, message_id):
    """The prose message that opened the newest turn (the user's), once: its key for clients."""
    turns = state.get('turns') or []
    if turns and not turns[-1]['user'] and isinstance(message_id, str):
        turns[-1]['user'] = message_id


def _think(turn):
    """Thinking time: the sum of the turn's thinking blocks when it had any, else the wait
    from its start to its first output."""
    value = turn.get('_blocks') if turn.get('_blocks') is not None else turn.get('_first')
    if value is not None:
        turn['thinkingMs'] = value
        turn['thinkingFrom'] = 'blocks' if turn.get('_blocks') is not None else 'first_output'


def _add_usage(turn, key, usage):
    """One model call's usage (by its id, so a call logged in several records counts once)."""
    calls = turn.setdefault('_calls', {})
    calls[key] = usage
    total = {name: sum(call.get(name, 0) for call in calls.values()) for name in ('input', 'output', 'cacheRead', 'cacheWrite', 'reasoning')}
    turn['usage'] = {name: value for name, value in total.items() if value or name in ('input', 'output')}
    turn['calls'] = len(calls)


def claude_prompt(message, record):
    """A user record that opens a turn: typed text or images, not a tool result, an
    interrupt notice or a compaction summary."""
    if message.get('role') != 'user' or record.get('isCompactSummary'):
        return False
    content = message.get('content')
    if isinstance(content, str):
        return bool(content.strip()) and not re.match(r'^\[Request interrupted by user', content)
    if not isinstance(content, list):
        return False
    kinds = [part.get('type') for part in content if isinstance(part, dict)]
    if 'tool_result' in kinds:
        return False
    texts = [_s(part, 'text') for part in content if isinstance(part, dict) and part.get('type') == 'text']
    if texts and all(re.match(r'^\[Request interrupted by user', text) for text in texts):
        return False
    return 'image' in kinds or any(text.strip() for text in texts)


def claude_turn(record, message, state, at):
    """Claude Code: a prompt opens a turn; each thinking block adds the wait before it
    (from the record before, a prompt or a tool result) to the turn's thinking time;
    `message.usage` adds that API call's tokens, once per `message.id`."""
    previous = state.get('turn_at', '')
    if at:
        state['turn_at'] = at
    if claude_prompt(message, record):
        open_turn(state, _s(record, 'uuid') or at, at)
        return
    turns = state.get('turns') or []
    if message.get('role') != 'assistant' or not turns:
        return
    turn = turns[-1]
    if at:
        turn['updated'] = at
    parts = [part for part in message.get('content') or [] if isinstance(part, dict)] if isinstance(message.get('content'), list) else []
    if any(part.get('type') in ('thinking', 'redacted_thinking') for part in parts):
        gap = _gap_ms(previous, at)
        if gap is not None:
            turn['_blocks'] = turn.get('_blocks', 0) + gap
    elif turn.get('_first') is None and any(part.get('type') in ('text', 'tool_use') for part in parts):
        turn['_first'] = _gap_ms(turn['started'], at)
    _think(turn)
    usage = message.get('usage')
    if isinstance(usage, dict):
        _add_usage(turn, _s(message, 'id') or _s(record, 'uuid') or at, {
            'input': _tokens(usage.get('input_tokens')), 'output': _tokens(usage.get('output_tokens')),
            'cacheRead': _tokens(usage.get('cache_read_input_tokens')), 'cacheWrite': _tokens(usage.get('cache_creation_input_tokens'))})


CODEX_OUTPUT = ('message', 'function_call', 'custom_tool_call', 'local_shell_call', 'web_search_call')


def codex_turn(kind, event, payload, state, at):
    """Codex rollouts: task_started (or a new turn_context) opens a turn; its thinking time is
    the wait to its first output (Codex logs no reasoning timing); token_count's
    `last_token_usage` adds each model call's tokens (a repeated total is the same call)."""
    turns = state.get('turns') or []
    identity = payload.get('turn_id') if isinstance(payload.get('turn_id'), str) else ''
    if identity and ((kind == 'event_msg' and event == 'task_started') or kind == 'turn_context') and not (turns and turns[-1]['id'] == identity):
        open_turn(state, identity, at)
        return
    if not turns:
        return
    turn = turns[-1]
    if kind == 'response_item' and event in CODEX_OUTPUT and (event != 'message' or payload.get('role') == 'assistant'):
        if at:
            turn['updated'] = at
        if turn.get('_first') is None:
            turn['_first'] = _gap_ms(turn['started'], at)
            _think(turn)
    elif kind == 'event_msg' and event == 'token_count' and isinstance(payload.get('info'), dict):
        info = payload['info']
        total, last = info.get('total_token_usage'), info.get('last_token_usage')
        if not isinstance(last, dict) or (total is not None and total == state.get('usage_total')):
            return
        state['usage_total'] = total
        cached = _tokens(last.get('cached_input_tokens'))
        _add_usage(turn, str(len(turn.get('_calls', {}))), {
            'input': max(0, _tokens(last.get('input_tokens')) - cached), 'output': _tokens(last.get('output_tokens')),
            'cacheRead': cached, 'cacheWrite': _tokens(last.get('cache_write_input_tokens')),
            'reasoning': _tokens(last.get('reasoning_output_tokens'))})
        if at:
            turn['updated'] = at


def turns_view(state, shown):
    """The turns opened by a message in [shown] (ids), oldest first, without bookkeeping."""
    return [{key: value for key, value in turn.items() if not key.startswith('_')}
            for turn in state.get('turns') or [] if turn.get('user') and turn['user'] in shown][-60:]
