"""Claude Code hooks for "needs input" / turn state, for agents the hub launches (opt-in).

Off by default: the screen classifier stays the only source until he sets
AGENT_HUB_CLAUDE_HOOKS=1 (or "claude_hooks": true in the node config). Then:

* bridge.launch adds `--settings <state>/claude-hooks/settings.json` to the
  Claude agents the hub starts. The file holds async command hooks that run
  claude_hook.py, which appends a few fields per event to
  <state>/claude-hooks/<session_id>.jsonl. Hooks from --settings merge with his
  own settings' hooks; they never block, answer or change anything.
* observe() reads the newest events of the pane's verified session (the id from
  claude_sessions' registry binding) and applies agent-deck's precedence
  (docs/status-detection.md, MIT): UserPromptSubmit / PreToolUse / PostToolUse →
  running; PermissionRequest / Notification(permission_prompt, elicitation…) →
  waiting; Notification(idle_prompt) → idle; Stop → done; SessionEnd → ended.
  A hook event wins for FRESH seconds, then the pane classifier decides again.
  The screen keeps the menu itself (its text and options) and a visible
  spinner, which always win over an older hook.
* pending_tool() names the exact tool_use waiting for permission: the
  PreToolUse with the same tool and input digest as the PermissionRequest
  (PermissionRequest itself carries no tool_use_id).
"""
import json
import os
from pathlib import Path
import shlex
import sys
import time

EVENTS = ('SessionStart', 'UserPromptSubmit', 'PreToolUse', 'PermissionRequest', 'PostToolUse', 'PostToolUseFailure',
          'Notification', 'Stop', 'SessionEnd')
TOOL_EVENTS = frozenset(('PreToolUse', 'PermissionRequest', 'PostToolUse', 'PostToolUseFailure'))
FRESH = 120
WAITING_NOTICES = {'permission_prompt': 'approval', 'elicitation_dialog': 'input', 'elicitation_url_dialog': 'input',
                   'agent_needs_input': 'input'}


def enabled(node_config=None):
    value = os.environ.get('AGENT_HUB_CLAUDE_HOOKS', '')
    return value.lower() in ('1', 'true', 'yes') or (node_config or {}).get('claude_hooks') is True


def transition(event):
    """(state, why) an event moves the session to, or None for events that say nothing."""
    name = event.get('hook_event_name')
    if name in ('UserPromptSubmit', 'PreToolUse', 'PostToolUse', 'PostToolUseFailure'):
        return 'running', name
    if name == 'PermissionRequest':
        return 'waiting', 'approval'
    if name == 'Notification':
        kind = event.get('notification_type', '')
        if kind in WAITING_NOTICES:
            return 'waiting', WAITING_NOTICES[kind]
        if kind == 'idle_prompt':
            return 'idle', kind
        return None
    if name == 'Stop':
        return 'done', 'background' if event.get('background_tasks') else 'stop'
    if name == 'SessionStart':
        return 'idle', event.get('source', 'startup')
    if name == 'SessionEnd':
        return 'ended', event.get('reason', '')
    return None


class ClaudeHooks:
    def __init__(self, state_dir, enabled=False, python=None, fresh=FRESH):
        self.enabled, self.fresh = enabled, fresh
        self.spool = Path(state_dir) / 'claude-hooks'
        self.python = python or sys.executable
        self.script = Path(__file__).resolve().with_name('claude_hook.py')

    def settings(self):
        command = shlex.join([self.python, '-I', str(self.script), str(self.spool)])
        handler = [{'type': 'command', 'command': command, 'async': True, 'timeout': 10}]
        return {'hooks': {name: [{**({'matcher': '*'} if name in TOOL_EVENTS else {}), 'hooks': handler}] for name in EVENTS}}

    def settings_path(self):
        """The --settings file for a new Claude agent, or None while hooks are off."""
        if not self.enabled:
            return None
        self.spool.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = self.spool / 'settings.json'
        text = json.dumps(self.settings(), indent=2) + '\n'
        if not path.exists() or path.read_text() != text:
            temporary = path.with_suffix('.tmp')
            temporary.write_text(text)
            os.chmod(temporary, 0o600)
            os.replace(temporary, path)
        return str(path)

    def events(self, session, tail=65_536):
        if not self.enabled or not isinstance(session, str) or len(session) != 36:
            return []
        path = self.spool / (session.lower() + '.jsonl')
        try:
            if path.is_symlink():
                return []
            with open(path, 'rb') as file:
                file.seek(max(0, os.fstat(file.fileno()).st_size - tail))
                data = file.read()
        except OSError:
            return []
        rows = []
        for line in data.splitlines():
            try:
                row = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if isinstance(row, dict) and isinstance(row.get('at'), (int, float)) and row.get('session_id', '').lower() == session.lower():
                rows.append(row)
        # Async hooks can finish out of order; the event time decides.
        return sorted(rows, key=lambda row: row['at'])

    def status(self, session, now=None):
        rows = self.events(session)
        for row in reversed(rows):
            moved = transition(row)
            if moved:
                now = time.time() if now is None else now
                return {'source': 'hooks', 'state': moved[0], 'why': moved[1], 'event': row.get('hook_event_name'),
                        'at': row['at'], 'fresh': now - row['at'] < self.fresh}
        return None

    def pending_tool(self, session):
        """The tool_use id a permission prompt waits on, when the last event is that prompt."""
        rows = self.events(session)
        if not rows or rows[-1].get('hook_event_name') != 'PermissionRequest':
            return None
        prompt = rows[-1]
        for row in reversed(rows[:-1]):
            if (row.get('hook_event_name') == 'PreToolUse' and row.get('tool_name') == prompt.get('tool_name')
                    and row.get('input_digest') == prompt.get('input_digest') and row.get('tool_use_id')):
                return row['tool_use_id']
        return None

    def observe(self, session, terminal, menu=False):
        """Merge the hook state into the screen's observation (agent-deck precedence)."""
        status = self.status(session) if session else None
        if not status:
            return terminal
        result = {**terminal, 'hook_status': status}
        if not status['fresh'] or status['state'] == 'ended':
            return result
        state = terminal.get('state')
        if menu or state == 'blocked':
            return result  # a menu on screen (its text, its options) or a runtime error is current
        if status['state'] == 'waiting':
            result.update(state='waiting', summary='Needs approval in the agent' if status['why'] == 'approval' else 'Needs input in the agent',
                          completion_confirmed=False, activity_confirmed=False)
        elif status['state'] == 'running' and state in ('done', 'unknown', 'idle', 'waiting'):
            result.update(state='running', summary='Working', completion_confirmed=False)
        elif status['state'] == 'done' and not terminal.get('activity_confirmed') and state in ('unknown', 'running', 'waiting'):
            background = status['why'] == 'background'
            result.update(state='done', summary='Waiting on its background work' if background else 'Turn ended; ready for review',
                          completion_confirmed=not background)
        elif status['state'] == 'idle' and state in ('unknown', 'waiting') and not terminal.get('activity_confirmed'):
            result.update(state='idle', summary='Ready for a new task', completion_confirmed=False)
        return result
