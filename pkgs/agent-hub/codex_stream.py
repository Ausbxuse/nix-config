"""Live Codex steps: join a running TUI's thread on its app-server daemon, read-only.

Codex TUIs are app-server clients of a shared daemon. A second client can
`thread/resume` a *loaded* thread by id ("rejoin") and then receives the same
`item/started|completed`, `turn/plan/updated` and `turn/diff/updated` stream the
TUI gets; `initialTurnsPage` backfills the newest turns. This observer:

* never resumes a thread that is not loaded (that would load it from disk),
  never passes settings with the resume (omitted options keep the owner's),
  never starts turns or answers server requests (approvals reach every
  subscriber; the owner's reply wins and `serverRequest/resolved` clears ours);
* opts out of token deltas, so a long turn does not flood it;
* drains notifications only when a preview asks, like ApprovalClient, and
  leaves (closes its connection) after 30 s without a reader.

Verified against a private `codex app-server` (private CODEX_HOME, scripted
model) and its recorded protocol (fixtures/steps/codex-appserver.jsonl): the
observer joins mid-turn, sees every item, and approval requests carry the
item's id. Off by default (AGENT_HUB_CODEX_STEPS=app-server): rollout tailing
gives the same steps a few seconds later, without joining his threads.
"""
from collections import OrderedDict
import copy
import datetime
import json
import os
import secrets
import threading
import time

from native import NativeCodex, NativeError
import steps as agent_steps

APPROVALS = ('item/commandExecution/requestApproval', 'item/fileChange/requestApproval', 'item/permissions/requestApproval')


def enabled(node_config=None):
    value = os.environ.get('AGENT_HUB_CODEX_STEPS') or (node_config or {}).get('codex_steps', '')
    return value == 'app-server'


def stamp(ms):
    try:
        return datetime.datetime.fromtimestamp(ms / 1000, datetime.UTC).isoformat(timespec='milliseconds').replace('+00:00', 'Z')
    except (TypeError, ValueError, OverflowError, OSError):
        return ''


class StepClient(NativeCodex):
    methods = frozenset(('thread/read', 'thread/resume'))
    capabilities = {'experimentalApi': True, 'optOutNotificationMethods': [
        'item/agentMessage/delta', 'item/reasoning/textDelta', 'item/reasoning/summaryTextDelta',
        'item/reasoning/summaryPartAdded', 'item/commandExecution/outputDelta', 'item/fileChange/outputDelta',
        'rawResponseItem/completed', 'thread/tokenUsage/updated', 'account/rateLimits/updated',
    ]}

    def __init__(self, path=None):
        super().__init__(path)
        self.binding, self.state, self.requests = None, {}, OrderedDict()
        self.touched, self.epoch = time.monotonic(), secrets.token_hex(8)

    def _close(self):
        super()._close()
        self.binding, self.state, self.requests = None, {}, OrderedDict()

    def apply(self, method, params):
        """One notification of the joined thread (also used to replay recorded fixtures)."""
        if method in ('item/started', 'item/completed', 'item/updated'):
            mapped = agent_steps.codex_item(params.get('item'))
            if mapped:
                identity, fields = mapped
                at = stamp(params.get('completedAtMs') or params.get('startedAtMs'))
                agent_steps.upsert(self.state, identity, at, updated=at, turnId=params.get('turnId'), **fields)
        elif method == 'turn/plan/updated':
            agent_steps.set_plan(self.state, params.get('plan'), 'codex', '', params.get('explanation'))
        elif method == 'turn/diff/updated' and isinstance(params.get('diff'), str):
            added, removed = agent_steps.patch_counts(params['diff'])
            self.state['turn_diff'] = {'turnId': params.get('turnId', ''), 'patch': params['diff'][:agent_steps.DIFF_CHARS],
                                       'added': added, 'removed': removed,
                                       **({'truncated': True} if len(params['diff']) > agent_steps.DIFF_CHARS else {})}
        elif method == 'turn/completed':
            turn = params.get('turn') or {}
            if turn.get('status') == 'interrupted':
                agent_steps.settle(self.state, 'cancelled')

    def event(self, value):
        super().event(value)
        params = value.get('params')
        if not isinstance(params, dict) or not self.binding or params.get('threadId') != self.binding['thread_id']:
            return
        method = value.get('method')
        if method in APPROVALS and type(value.get('id')) in (int, str):
            # Remember which item waits; never answer (a read-only observer must not).
            if isinstance(params.get('itemId'), str):
                self.requests[json.dumps(value['id'])] = {'itemId': params['itemId'], 'method': method,
                                                          'command': params.get('command') if isinstance(params.get('command'), str) else None}
                while len(self.requests) > 16:
                    self.requests.popitem(last=False)
            return
        if method == 'serverRequest/resolved':
            self.requests.pop(json.dumps(params.get('requestId')), None)
            return
        try:
            self.apply(method, params)
        except (TypeError, ValueError, KeyError, AttributeError):
            pass  # A changed item shape must not break the observer.

    def backfill(self, response):
        turns = (response.get('initialTurnsPage') or {}).get('data') or []
        for turn in reversed(turns) if (response.get('initialTurnsPage') or {}).get('sortDirection', 'desc') != 'asc' else turns:
            for item in turn.get('items') or []:
                self.apply('item/completed', {'item': item, 'turnId': turn.get('id')})

    def drain(self, duration=.03):
        import websocket
        end = time.monotonic() + duration
        for _ in range(512):
            if time.monotonic() >= end:
                break
            self.ws.settimeout(max(.001, end - time.monotonic()))
            try:
                value = self.receive()
            except websocket.WebSocketTimeoutException:
                break
            if 'method' in value:
                self.event(value)

    def sync(self, binding):
        self.touched = time.monotonic()
        if self.binding is not None and self.binding != binding:
            self._close()
        thread = self.thread(binding, fresh=self.binding is None)
        if thread['status'].get('type') == 'notLoaded':
            self._close()  # never load a thread the TUI is not running
            return None
        if self.binding is None:
            self.binding = copy.deepcopy(binding)
            response = self.call('thread/resume', {'threadId': binding['thread_id'], 'path': binding['path'], 'excludeTurns': True,
                                                   'initialTurnsPage': {'limit': 3, 'itemsView': 'full', 'sortDirection': 'desc'}})
            current = response.get('thread', {})
            if current.get('id') != binding['thread_id'] or current.get('cwd') != binding['cwd'] or current.get('path') != binding['path']:
                self.close()
                raise NativeError('Live thread changed. Refresh before reading its steps.')
            self.backfill(response)
        self.drain()
        return {'steps': agent_steps.view(self.state, None, 300, 1_000_000), 'plan': copy.deepcopy(self.state.get('plan')),
                'turn_diff': copy.deepcopy(self.state.get('turn_diff')),
                'waiting': [dict(request) for request in self.requests.values()]}


class CodexSteps:
    """One observer per joined thread, closed when no preview has read it for 30 s."""

    def __init__(self, path=None, enabled=False):
        self.path, self.enabled = path, enabled
        self.clients, self.lock = OrderedDict(), threading.RLock()
        self.stop, self.reaper = threading.Event(), None

    def expire(self):
        with self.lock:
            now = time.monotonic()
            for key, client in list(self.clients.items()):
                if now - client.touched > 30:
                    self.clients.pop(key).close()

    def maintain(self):
        while not self.stop.wait(10):
            self.expire()

    def read(self, binding):
        if not self.enabled:
            return None
        with self.lock:
            self.expire()
            if self.reaper is None:
                self.reaper = threading.Thread(target=self.maintain, name='hub-codex-steps-expiry', daemon=True)
                self.reaper.start()
            identity = binding['thread_id']
            client = self.clients.get(identity) or StepClient(self.path)
            self.clients[identity] = client
            self.clients.move_to_end(identity)
            while len(self.clients) > 8:
                self.clients.popitem(last=False)[1].close()
        try:
            with client.lock:
                return client.sync(binding)
        except Exception:
            client.close()
            return None

    def close(self):
        self.stop.set()
        with self.lock:
            for client in self.clients.values():
                client.close()
            self.clients.clear()


def merge(logged, live, anchor=''):
    """Rollout steps (anchored to prose) patched by the live observer's newer view of the same ids;
    live-only steps (still running, not yet in the rollout) follow, anchored at [anchor]."""
    by_id = OrderedDict((step['id'], dict(step)) for step in logged)
    for step in live or []:
        current = by_id.get(step['id'])
        if current is None:
            by_id[step['id']] = {**step, 'after': anchor}
        elif not (current['status'] in agent_steps.FINAL and step['status'] not in agent_steps.FINAL):
            by_id[step['id']] = {**current, **{key: value for key, value in step.items() if key not in ('after', 'created')}}
    return list(by_id.values())


def overlay_approvals(steps, waiting, anchor=''):
    """Approval is a state of the tool row: the item a pending request names becomes
    pending_approval; one the logs have not shown yet is added from the request."""
    if not waiting:
        return steps
    by_id = {step['id']: step for step in steps}
    for request in waiting:
        identity = request.get('itemId')
        if not isinstance(identity, str) or not identity:
            continue
        step = by_id.get(identity)
        if step is None:
            kind = 'edit' if 'fileChange' in request.get('method', '') else 'execute' if 'commandExecution' in request.get('method', '') else 'other'
            title = agent_steps.shell_title(request.get('command')) if request.get('command') else {'edit': 'Edit', 'execute': 'Command'}.get(kind, 'Permissions')
            step = {'id': identity, 'toolCallId': identity, 'title': title, 'kind': kind, 'status': 'pending_approval',
                    'locations': [], 'content': [], 'after': anchor, 'created': '', '_meta': {'source': 'codex'}}
            steps.append(step)
            by_id[identity] = step
        elif step['status'] not in agent_steps.FINAL:
            step['status'] = 'pending_approval'
    return steps
