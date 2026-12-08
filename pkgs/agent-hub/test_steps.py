"""Structured steps: Claude JSONL, Codex rollouts (current, legacy, .zst), the Codex
app-server stream (recorded protocol + an optional private server), hooks, caps."""
import copy
import json
import os
from pathlib import Path
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from unittest.mock import patch

import bridge
import claude_hooks
import codex_stream
import steps
from transcripts import Transcripts
from updates import Updates, apply_update

HERE = Path(__file__).resolve().parent
FIXTURES = HERE / 'fixtures' / 'steps'


def replay(name, mapper):
    state = {}
    for line in (FIXTURES / name).read_text().splitlines():
        mapper(json.loads(line), state)
    return state


def record(role, *parts, **extra):
    return {'type': role, 'uuid': extra.pop('uuid', ''), 'timestamp': extra.pop('timestamp', '2026-11-30T00:00:00Z'),
            'message': {'role': role, 'content': list(parts)}, **extra}


def zstd_compress(data):
    try:
        from compression import zstd
        return zstd.compress(data)
    except ImportError:
        if not shutil.which('zstd'):
            raise unittest.SkipTest('zstd is required')
        return subprocess.run(['zstd', '-q', '-c'], input=data, capture_output=True, check=True).stdout


class ClaudeSteps(unittest.TestCase):
    def test_fixture_calls_settle_with_edits_patches_failures_and_denials(self):
        state = replay('claude-session.jsonl', steps.claude_record)
        rows = list(state['steps'].values())
        self.assertGreater(len(rows), 30)
        # every tool_use met its tool_result: nothing left running
        self.assertTrue(all(row['status'] in steps.FINAL for row in rows))
        self.assertTrue(all(row['kind'] in steps.KINDS and row['status'] in steps.STATUSES for row in rows))
        edits = [row for row in rows if row['_meta']['tool'] == 'Edit']
        self.assertTrue(edits)
        for edit in edits:
            diff = edit['content'][0]
            self.assertEqual('diff', diff['type'])
            self.assertTrue(diff['patch'].startswith('--- a/'))
            self.assertIn('@@ -', diff['patch'])
            self.assertIsInstance(diff['oldText'], str)
            self.assertEqual(edit['locations'][0]['path'], diff['path'])
            self.assertEqual((edit['_meta']['added'], edit['_meta']['removed']), steps.patch_counts(diff['patch']))
        writes = [row for row in rows if row['_meta']['tool'] == 'Write']
        self.assertTrue(writes and all(row['content'][0]['oldText'] is None and row['content'][0]['patch'] for row in writes))
        self.assertTrue(all(row['_meta']['added'] > 0 and row['_meta']['removed'] == 0 for row in writes))
        failed = [row for row in rows if row['status'] == 'failed']
        self.assertTrue(failed and all(row['_meta'].get('exit') == 1 for row in failed))
        denied = [row for row in rows if row['status'] == 'denied']
        self.assertEqual(['rule'], [row['_meta']['denial'] for row in denied])

    def test_tool_use_is_running_until_its_result_patches_it_in_place(self):
        state = {}
        steps.claude_record(record('assistant', {'type': 'tool_use', 'id': 'toolu_1', 'name': 'Bash', 'input': {'command': 'ls\nwc'}}), state)
        steps.claude_record(record('assistant', {'type': 'tool_use', 'id': 'toolu_2', 'name': 'Read', 'input': {'file_path': '/a.py', 'offset': 7}}), state)
        self.assertEqual(['in_progress', 'in_progress'], [row['status'] for row in state['steps'].values()])
        self.assertEqual('ls', state['steps']['toolu_1']['title'])
        self.assertEqual([{'path': '/a.py', 'line': 7}], state['steps']['toolu_2']['locations'])
        steps.claude_record(record('user', {'type': 'tool_result', 'tool_use_id': 'toolu_1', 'content': 'a\nb'},
                                   toolUseResult={'stdout': 'a\nb', 'stderr': '', 'interrupted': False}), state)
        self.assertEqual(['toolu_1', 'toolu_2'], list(state['steps']))  # same place, patched
        self.assertEqual('completed', state['steps']['toolu_1']['status'])
        self.assertEqual('a\nb', state['steps']['toolu_1']['content'][0]['content']['text'])
        self.assertEqual(2, state['steps']['toolu_1']['_meta']['lines'])

    def test_todowrite_is_the_plan_and_rejections_interrupts_are_row_states(self):
        state = {}
        steps.claude_record(record('assistant', {'type': 'tool_use', 'id': 'toolu_p', 'name': 'TodoWrite', 'input': {'todos': [
            {'content': 'Map the log', 'status': 'completed', 'activeForm': 'Mapping the log'},
            {'content': 'Write tests', 'status': 'in_progress', 'activeForm': 'Writing tests'},
            {'content': 'Ship', 'status': 'pending', 'activeForm': 'Shipping'}]}}), state)
        steps.claude_record(record('user', {'type': 'tool_result', 'tool_use_id': 'toolu_p', 'content': 'ok'}), state)
        self.assertFalse(state.get('steps'))
        self.assertEqual(['completed', 'in_progress', 'pending'], [entry['status'] for entry in state['plan']['entries']])
        self.assertEqual('Write tests', state['plan']['entries'][1]['content'])
        steps.claude_record(record('assistant', {'type': 'tool_use', 'id': 'toolu_e', 'name': 'MultiEdit', 'input': {
            'file_path': '/x.py', 'edits': [{'old_string': 'a', 'new_string': 'b'}, {'old_string': 'c', 'new_string': 'd'}]}}), state)
        self.assertEqual(2, len(state['steps']['toolu_e']['content']))
        steps.claude_record(record('user', {'type': 'tool_result', 'tool_use_id': 'toolu_e', 'is_error': True,
            'content': "The user doesn't want to proceed with this tool use. The tool use was rejected."}), state)
        self.assertEqual(('denied', 'user'), (state['steps']['toolu_e']['status'], state['steps']['toolu_e']['_meta']['denial']))
        # the proposed diffs stay on the row, with the reason after them
        self.assertEqual(['diff', 'diff', 'content'], [item['type'] for item in state['steps']['toolu_e']['content']])
        steps.claude_record(record('assistant', {'type': 'tool_use', 'id': 'toolu_b', 'name': 'Bash', 'input': {'command': 'sleep 99'}}), state)
        steps.claude_record(record('user', {'type': 'text', 'text': '[Request interrupted by user for tool use]'}), state)
        self.assertEqual('cancelled', state['steps']['toolu_b']['status'])
        # sidechain (subagent) calls are not this agent's rows
        steps.claude_record({**record('assistant', {'type': 'tool_use', 'id': 'toolu_s', 'name': 'Bash', 'input': {}}), 'isSidechain': True}, state)
        self.assertNotIn('toolu_s', state['steps'])


class CodexRolloutSteps(unittest.TestCase):
    def test_legacy_function_calls_patch_apply_end_and_update_plan(self):
        state = replay('codex-rollout-legacy.jsonl', steps.codex_record)
        rows = list(state['steps'].values())
        edits = [row for row in rows if row['kind'] == 'edit']
        self.assertEqual(4, len(edits))
        self.assertTrue(all(item['type'] == 'diff' and item.get('patch') for row in edits for item in row['content']))
        self.assertEqual(316, edits[0]['_meta']['added'])
        self.assertEqual(6, len(state['plan']['entries']))
        self.assertEqual(['completed'] * 10 + ['in_progress'] * 3, [row['status'] for row in rows])  # the log ends mid-run

    def test_current_item_completed_and_code_mode_plan(self):
        state = replay('codex-rollout-items.jsonl', steps.codex_record)
        rows = list(state['steps'].values())
        self.assertTrue(all(row['status'] in steps.FINAL for row in rows))
        self.assertTrue(any(row['_meta'].get('item') == 'commandExecution' and row['kind'] in ('read', 'search') for row in rows))
        edit = next(row for row in rows if row['kind'] == 'edit')
        self.assertTrue(edit['content'][0]['patch'] and edit['_meta']['added'])
        self.assertEqual('in_progress', state['plan']['entries'][0]['status'])
        self.assertGreaterEqual(len(state['plan']['entries']), 3)

    def test_private_server_rollout_uses_the_app_server_item_ids(self):
        state = replay('codex-rollout-private.jsonl', steps.codex_record)
        self.assertEqual(['call_exec_1', 'call_patch_1', 'call_patch_2', 'call_exec_2'], list(state['steps']))
        self.assertEqual(['completed', 'completed', 'completed', 'failed'], [row['status'] for row in state['steps'].values()])
        added = state['steps']['call_patch_1']['content'][0]
        self.assertEqual((None, 'first line\nsecond line\n'), (added['oldText'], added['newText']))
        edited = state['steps']['call_patch_2']['content'][0]
        self.assertIn('+fixture, edited', edited['patch'])
        self.assertEqual(1, state['steps']['call_exec_2']['_meta']['exit'])

    def test_compressed_rollouts_are_found_and_read_and_the_plain_file_wins(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / 'sessions'
            day = root / '2026' / '11' / '30'
            day.mkdir(parents=True)
            data = (FIXTURES / 'codex-rollout-private.jsonl').read_bytes()
            zipped = day / 'rollout-2026-11-30T02-02-30-01a22be7-f1b7-7f70-bd48-a3cec9e814b6.jsonl.zst'
            zipped.write_bytes(zstd_compress(data))
            transcripts = Transcripts(root=root, claude_root=Path(folder) / 'claude' / 'projects')
            self.assertEqual([zipped], transcripts.candidates())
            self.assertEqual([zipped], transcripts.for_cwd('/work/project'))
            cwd, messages = transcripts.read(zipped)
            self.assertEqual('/work/project', cwd)
            self.assertEqual(['user', 'assistant'], [message['role'] for message in messages])
            result = transcripts.structured(zipped, 'codex', False, messages, messages)
            self.assertEqual(4, len(result['steps']))
            self.assertEqual([(messages[0]['id'], {'input': 50, 'output': 25})], [(turn['user'], turn['usage']) for turn in result['turns']])
            plain = zipped.with_suffix('')
            plain.write_bytes(data)
            transcripts.scanned = 0
            self.assertEqual([plain], transcripts.candidates())


class Turns(unittest.TestCase):
    """Per-turn thinking time and token usage (README "Steps": `turns`)."""

    def test_claude_fixture_thinking_is_the_wait_before_each_thinking_block(self):
        state = replay('claude-session.jsonl', steps.claude_record)
        turns = state['turns']
        self.assertEqual(11, len(turns))  # one per typed prompt; tool results and the slice's opening mid-turn records open none
        # 04:03:05.166 prompt -> 04:03:09.901 thinking (4735 ms); 04:03:12.974 tool result -> 04:03:21.685 thinking (8711 ms)
        self.assertEqual((13_446, 'blocks'), (turns[0]['thinkingMs'], turns[0]['thinkingFrom']))
        # no thinking block: the wait from the prompt (04:03:21.833) to the first text (04:03:24.169)
        self.assertEqual((2_336, 'first_output'), (turns[1]['thinkingMs'], turns[1]['thinkingFrom']))
        self.assertTrue(all('usage' not in turn for turn in turns))  # the redacted log keeps no usage
        self.assertEqual(['blocks'] * 9, [turn['thinkingFrom'] for turn in turns[2:]])

    def test_claude_usage_counts_each_api_call_once(self):
        lines = (FIXTURES / 'claude-session.jsonl').read_text().splitlines()
        state = {}
        for line in lines:
            steps.claude_record(json.loads(line), state)
        prompt = record('user', {'type': 'text', 'text': 'and now?'}, uuid='u-1', timestamp='2026-11-30T05:00:00Z')
        usage = {'input_tokens': 6, 'cache_read_input_tokens': 40_000, 'cache_creation_input_tokens': 1_200, 'output_tokens': 310}
        thinking = record('assistant', {'type': 'thinking', 'thinking': ''}, timestamp='2026-11-30T05:00:12Z')
        thinking['message'].update(id='msg_1', usage={**usage, 'output_tokens': 12})  # streamed: a smaller count first
        text = record('assistant', {'type': 'text', 'text': 'done'}, timestamp='2026-11-30T05:00:14Z')
        text['message'].update(id='msg_1', usage=usage)
        second = record('assistant', {'type': 'text', 'text': 'also'}, timestamp='2026-11-30T05:00:20Z')
        second['message'].update(id='msg_2', usage={'input_tokens': 4, 'output_tokens': 90, 'cache_read_input_tokens': 41_500})
        for item in (prompt, thinking, text, second):
            steps.claude_record(item, state)
        turn = state['turns'][-1]
        self.assertEqual('u-1', turn['id'])
        self.assertEqual({'input': 10, 'output': 400, 'cacheRead': 81_500, 'cacheWrite': 1_200}, turn['usage'])
        self.assertEqual((12_000, 'blocks', 2), (turn['thinkingMs'], turn['thinkingFrom'], turn['calls']))
        self.assertNotIn('_calls', state['turns'][-2])  # a closed turn keeps only its totals

    def test_codex_rollout_usage_from_token_count_and_first_output(self):
        state = replay('codex-rollout-private.jsonl', steps.codex_record)
        [turn] = state['turns']
        self.assertEqual('01a22be8-f3c8-7812-9c06-cfabaf416e91', turn['id'])
        self.assertEqual({'input': 50, 'output': 25}, turn['usage'])
        self.assertEqual(5, turn['calls'])
        # task_started 10:03:36.777 -> first function_call 10:03:38.333
        self.assertEqual((1_556, 'first_output'), (turn['thinkingMs'], turn['thinkingFrom']))
        # Codex repeats a token_count (same total) when only its rate limits change: counted once
        last = [line for line in (FIXTURES / 'codex-rollout-private.jsonl').read_text().splitlines() if '"token_count"' in line][-1]
        steps.codex_record(json.loads(last), state)
        self.assertEqual({'input': 50, 'output': 25}, state['turns'][0]['usage'])

    def test_older_rollouts_get_thinking_time_without_usage(self):
        for name in ('codex-rollout-items.jsonl', 'codex-rollout-legacy.jsonl'):
            turns = replay(name, steps.codex_record)['turns']
            self.assertTrue(turns and all(turn['thinkingMs'] > 0 and 'usage' not in turn for turn in turns), name)

    def test_cached_input_is_split_from_new_input(self):
        state = {}
        steps.codex_record({'type': 'event_msg', 'timestamp': '2026-11-30T00:00:00Z', 'payload': {'type': 'task_started', 'turn_id': 't1'}}, state)
        steps.codex_record({'type': 'event_msg', 'timestamp': '2026-11-30T00:00:09Z', 'payload': {'type': 'token_count', 'info': {
            'total_token_usage': {'input_tokens': 9000}, 'last_token_usage': {'input_tokens': 9000, 'cached_input_tokens': 8000,
                                                                              'output_tokens': 700, 'reasoning_output_tokens': 500}}}}, state)
        self.assertEqual({'input': 1000, 'output': 700, 'cacheRead': 8000, 'reasoning': 500}, state['turns'][0]['usage'])
        self.assertNotIn('thinkingMs', state['turns'][0])  # no output yet

class AppServerSteps(unittest.TestCase):
    binding = {'thread_id': '01a22be9-3df8-7923-b944-3b8c51be993a', 'cwd': '/work/project', 'path': '/x.jsonl'}

    def client(self):
        client = codex_stream.StepClient(path='/nonexistent')
        client.binding = dict(self.binding)
        return client

    def test_recorded_protocol_updates_steps_in_place_and_tracks_approvals(self):
        client = self.client()
        seen_waiting = []
        for line in (FIXTURES / 'codex-appserver.jsonl').read_text().splitlines():
            client.event(json.loads(line))
            if client.requests:
                seen_waiting.append([request['itemId'] for request in client.requests.values()])
            if json.loads(line).get('method') == 'item/started' and 'call_exec_1' in client.state.get('steps', {}):
                pass
        self.assertEqual([['call_patch_1'], ['call_patch_2']], [list(x) for x in dict.fromkeys(tuple(w) for w in seen_waiting)])
        self.assertEqual({}, dict(client.requests))  # serverRequest/resolved cleared both; we never answered
        rows = client.state['steps']
        self.assertEqual(['call_exec_1', 'call_patch_1', 'call_patch_2', 'call_exec_2'], list(rows))
        self.assertEqual(['completed', 'completed', 'completed', 'failed'], [row['status'] for row in rows.values()])
        self.assertEqual('List', rows['call_exec_1']['title'].split()[0])
        self.assertIn('first line', rows['call_patch_1']['content'][0]['newText'])
        self.assertIn('notes.txt', client.state['turn_diff']['patch'])

    def test_started_item_is_in_progress_until_completed(self):
        client = self.client()
        events = [json.loads(line) for line in (FIXTURES / 'codex-appserver.jsonl').read_text().splitlines()]
        started = next(event for event in events if event.get('method') == 'item/started')
        client.event(started)
        self.assertEqual('in_progress', client.state['steps']['call_exec_1']['status'])
        client.event({'id': 9, 'method': 'item/commandExecution/requestApproval',
                      'params': {'threadId': self.binding['thread_id'], 'turnId': 't', 'itemId': 'call_exec_1', 'command': 'ls'}})
        rows = codex_stream.overlay_approvals(steps.view(client.state), [dict(r) for r in client.requests.values()])
        self.assertEqual('pending_approval', rows[0]['status'])
        # another thread's notifications are ignored
        client.event({**started, 'params': {**started['params'], 'threadId': 'other', 'item': {**started['params']['item'], 'id': 'x'}}})
        self.assertNotIn('x', client.state['steps'])

    def test_plan_notification_and_backfill_from_resume_page(self):
        client = self.client()
        client.event({'method': 'turn/plan/updated', 'params': {'threadId': self.binding['thread_id'], 'turnId': 't', 'explanation': 'why',
                      'plan': [{'step': 'one', 'status': 'completed'}, {'step': 'two', 'status': 'inProgress'}]}})
        self.assertEqual([('one', 'completed'), ('two', 'in_progress')], [(e['content'], e['status']) for e in client.state['plan']['entries']])
        read = json.loads((FIXTURES / 'codex-appserver-read.json').read_text())['result']['thread']
        client.backfill({'initialTurnsPage': {'data': list(reversed(read['turns']))}})
        self.assertEqual(['call_exec_1', 'call_patch_1', 'call_patch_2', 'call_exec_2'], list(client.state['steps']))

    def test_merge_prefers_live_status_and_overlay_adds_unlogged_waiting_items(self):
        logged = [{'id': 'a', 'toolCallId': 'a', 'title': 'ls', 'kind': 'execute', 'status': 'completed', 'after': 'm1', 'content': [], 'locations': []}]
        live = [{'id': 'a', 'toolCallId': 'a', 'title': 'ls', 'kind': 'execute', 'status': 'in_progress', 'after': '', 'content': [], 'locations': []},
                {'id': 'b', 'toolCallId': 'b', 'title': 'make', 'kind': 'execute', 'status': 'in_progress', 'after': '', 'content': [], 'locations': []}]
        merged = codex_stream.merge(logged, live, anchor='m2')
        self.assertEqual([('a', 'completed', 'm1'), ('b', 'in_progress', 'm2')], [(s['id'], s['status'], s['after']) for s in merged])
        merged = codex_stream.overlay_approvals(merged, [{'itemId': 'c', 'method': 'item/commandExecution/requestApproval',
                                                          'command': "/bin/zsh -lc 'rm -rf build'"}], anchor='m2')
        self.assertEqual(('c', 'pending_approval', 'rm -rf build', 'execute'), tuple(merged[-1][k] for k in ('id', 'status', 'title', 'kind')))

    @unittest.skipUnless(os.environ.get('AGENT_HUB_TEST_CODEX') and shutil.which('codex'),
                         'Set AGENT_HUB_TEST_CODEX for a private codex app-server (private CODEX_HOME, scripted model)')
    def test_observer_joins_a_private_app_server_turn(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder, tempfile.TemporaryDirectory(prefix='hs-', dir='/tmp') as short:
            root = Path(folder)
            home, work = root / 'codex-home', root / 'project'
            home.mkdir(); work.mkdir()
            (work / 'README').write_text('fixture\n')
            portfile = root / 'port'
            mock = subprocess.Popen([sys.executable, '-I', str(FIXTURES / 'mock_responses.py'), str(portfile), str(root / 'mock.log'), str(work)])
            def stop(process):
                process.kill()
                process.wait(5)
            for _ in range(100):
                if portfile.exists() and portfile.read_text():
                    break
                time.sleep(.05)
            (home / 'config.toml').write_text(
                f'model = "gpt-5.5"\nmodel_provider = "mock"\napproval_policy = "never"\nsandbox_mode = "danger-full-access"\n'
                f'[model_providers.mock]\nname = "mock"\nbase_url = "http://127.0.0.1:{portfile.read_text()}/v1"\n'
                f'wire_api = "responses"\nrequest_max_retries = 0\nstream_max_retries = 0\n')
            sock = Path(short) / 'a.sock'
            env = {k: v for k, v in os.environ.items() if not k.startswith(('OPENAI', 'CODEX'))}
            env.update(CODEX_HOME=str(home), HOME=str(root))
            server = subprocess.Popen(['codex', 'app-server', '--listen', f'unix://{sock}'], env=env, cwd=work,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                self.private_turn(sock, work)
            finally:
                stop(server)
                stop(mock)

    def private_turn(self, sock, work):
        for _ in range(200):
            if sock.exists():
                break
            time.sleep(.05)
        os.chmod(sock, 0o600)
        owner = codex_stream.StepClient(sock)
        owner.methods = frozenset(('thread/start', 'turn/start', 'thread/read'))
        thread = owner.call('thread/start', {'cwd': str(work)})['thread']
        owner.call('turn/start', {'threadId': thread['id'], 'input': [{'type': 'text', 'text': 'go', 'text_elements': []}]})
        time.sleep(.3)
        path = owner.call('thread/read', {'threadId': thread['id'], 'includeTurns': False})['thread']['path']
        manager = codex_stream.CodexSteps(sock, enabled=True)
        self.addCleanup(manager.close)
        binding = {'thread_id': thread['id'], 'cwd': str(work), 'path': path}
        seen, deadline = {}, time.monotonic() + 30
        while time.monotonic() < deadline:
            result = manager.read(binding)
            self.assertIsNotNone(result)
            for row in result['steps']:
                seen.setdefault(row['id'], set()).add(row['status'])
            if len(seen) == 4 and all(s & steps.FINAL for s in seen.values()):
                break
            time.sleep(.1)
            owner.call('thread/read', {'threadId': thread['id'], 'includeTurns': False})  # the owner keeps reading too
        self.assertEqual({'call_exec_1', 'call_patch_1', 'call_patch_2', 'call_exec_2'}, set(seen))
        self.assertIn('failed', seen['call_exec_2'])
        self.assertIn('notes.txt', result['turn_diff']['patch'])
        owner.close()
        manager.close()


class PreviewIntegration(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        (self.root / 'projects' / 'p').mkdir(parents=True)
        self.log = self.root / 'projects' / 'p' / 's.jsonl'
        self.transcripts = Transcripts(root=self.root / 'sessions', claude_root=self.root / 'projects')

    def write(self, records):
        with open(self.log, 'a') as file:
            for item in records:
                file.write(json.dumps({'cwd': '/w', **item}) + '\n')

    def test_steps_have_their_own_cap_and_anchor_to_the_messages_shown(self):
        self.write([record('user', {'type': 'text', 'text': 'first question here'}, uuid='11111111-1111-1111-1111-111111111111')])
        for index in range(120):
            self.write([record('assistant', {'type': 'tool_use', 'id': f'toolu_{index}', 'name': 'Bash', 'input': {'command': f'echo {index}'}}),
                        record('user', {'type': 'tool_result', 'tool_use_id': f'toolu_{index}', 'content': str(index)})])
        self.write([record('assistant', {'type': 'text', 'text': 'all done'}, uuid='22222222-2222-2222-2222-222222222222')])
        self.write([record('assistant', {'type': 'tool_use', 'id': 'toolu_last', 'name': 'Read', 'input': {'file_path': '/w/a'}})])
        _, messages = self.transcripts.read_claude(self.log)
        self.assertEqual(['first question here', 'all done'], [m['text'] for m in messages])  # tools never displace prose
        live = self.transcripts.structured(self.log, 'claude', False, messages, messages)['steps']
        self.assertEqual(40, len(live))
        self.assertEqual(('toolu_last', 'in_progress', messages[-1]['id']), (live[-1]['id'], live[-1]['status'], live[-1]['after']))
        # A preview stopping at the first message only shows the steps that follow it.
        self.transcripts.read_claude(self.log, True)
        only_first = self.transcripts.structured(self.log, 'claude', True, messages[:1], messages)['steps']
        self.assertEqual(120, len(only_first))
        self.assertTrue(all(step['after'] == messages[0]['id'] for step in only_first))
        self.assertLess(len(json.dumps(self.transcripts.structured(self.log, 'claude', True, messages, messages)['steps'])), 1_000_000)

    def test_live_packets_patch_a_step_in_place(self):
        self.write([record('user', {'type': 'text', 'text': 'go'}, uuid='11111111-1111-1111-1111-111111111111'),
                    record('assistant', {'type': 'tool_use', 'id': 'toolu_a', 'name': 'Bash', 'input': {'command': 'make'}})])
        _, messages = self.transcripts.read_claude(self.log)
        before = {'messages': messages, **self.transcripts.structured(self.log, 'claude', False, messages, messages)}
        updates = Updates()
        first = updates.response('scope', before)
        self.write([record('user', {'type': 'tool_result', 'tool_use_id': 'toolu_a', 'content': 'built'},
                           toolUseResult={'stdout': 'built', 'stderr': ''})])
        _, messages = self.transcripts.read_claude(self.log)
        after = {'messages': messages, **self.transcripts.structured(self.log, 'claude', False, messages, messages)}
        delta = updates.response('scope', after, first['version'])
        self.assertIn('changes', delta)
        paths = [change[1] for change in delta['changes']]
        self.assertIn(['steps', 0, 'status'], paths)
        self.assertFalse(any(path[:1] == ['messages'] for path in paths))
        self.assertEqual(after, apply_update(first, delta))

    def test_turns_are_keyed_by_the_prompt_message_shown(self):
        prompt = record('user', {'type': 'text', 'text': 'how long?'}, uuid='11111111-1111-1111-1111-111111111111', timestamp='2026-11-30T00:00:00Z')
        reply = record('assistant', {'type': 'text', 'text': 'twelve seconds'}, uuid='22222222-2222-2222-2222-222222222222', timestamp='2026-11-30T00:00:12Z')
        reply['message'].update(id='msg_1', usage={'input_tokens': 3, 'output_tokens': 42})
        self.write([prompt, reply])
        _, messages = self.transcripts.read_claude(self.log)
        result = self.transcripts.structured(self.log, 'claude', False, messages, messages)
        self.assertEqual([{'id': '11111111-1111-1111-1111-111111111111', 'user': messages[0]['id'], 'started': '2026-11-30T00:00:00Z',
                           'updated': '2026-11-30T00:00:12Z', 'thinkingMs': 12_000, 'thinkingFrom': 'first_output',
                           'usage': {'input': 3, 'output': 42}, 'calls': 1}], result['turns'])
        # a preview that does not show the prompt gets no turns key at all
        self.assertNotIn('turns', self.transcripts.structured(self.log, 'claude', False, messages[1:], messages))

    def test_archive_parser_state_gets_no_steps(self):
        state = dict(cwd='', session='', turn='', lifecycle={}, messages=[])
        self.transcripts._parse_record(json.dumps({'cwd': '/w', **record('assistant', {'type': 'tool_use', 'id': 't', 'name': 'Bash', 'input': {}})}), state, 'claude')
        self.assertNotIn('steps', state)


class Hooks(unittest.TestCase):
    session = '3b1f2c4d-1111-4222-8333-944455556666'

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.hooks = claude_hooks.ClaudeHooks(folder.name, enabled=True, python=sys.executable)
        self.hooks.settings_path()

    def fire(self, **event):
        payload = json.dumps({'session_id': self.session, 'cwd': '/w', **event})
        subprocess.run(shlex.split(self.hooks.settings()['hooks']['Stop'][0]['hooks'][0]['command']),
                       input=payload.encode(), check=True, env={**os.environ, 'TMUX_PANE': '%7'})
        time.sleep(.002)

    def test_off_by_default_and_launch_flag_only_when_on(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('AGENT_HUB_CLAUDE_HOOKS', None)
            self.assertFalse(claude_hooks.enabled({}))
        self.assertTrue(claude_hooks.enabled({'claude_hooks': True}))
        self.assertIsNone(claude_hooks.ClaudeHooks('/nonexistent', enabled=False).settings_path())
        settings = json.loads(Path(self.hooks.settings_path()).read_text())
        self.assertEqual(set(claude_hooks.EVENTS), set(settings['hooks']))
        self.assertEqual('*', settings['hooks']['PreToolUse'][0]['matcher'])
        self.assertNotIn('matcher', settings['hooks']['Stop'][0])
        self.assertTrue(all(group['hooks'][0]['async'] for group in (g[0] for g in settings['hooks'].values())))
        commands = []
        with patch('bridge.run', side_effect=lambda conn, args, *a, **k: commands.append(args) or '%9\n'):
            bridge.launch({'kind': 'local', 'socket': '/x'}, '/w', 'task', 'claude', claude_settings='/s.json')
            bridge.launch({'kind': 'ssh', 'target': 'h'}, '/w', 'task', 'claude', claude_settings='/s.json')
            bridge.launch({'kind': 'local', 'socket': '/x'}, '/w', 'task', 'claude')
        launched = [args[-1] for args in commands if args[0] in ('new-window', 'has-session', 'new-session') and len(args) > 3]
        self.assertIn("claude --settings /s.json -- task", launched[0])
        self.assertTrue(all('--settings' not in command for command in launched[1:]))

    def test_hook_events_drive_state_with_screen_menu_and_spinner_winning(self):
        self.fire(hook_event_name='UserPromptSubmit', prompt='secret words never stored')
        self.fire(hook_event_name='PreToolUse', tool_name='Bash', tool_use_id='toolu_9', tool_input={'command': 'rm x'})
        spool = (self.hooks.spool / (self.session + '.jsonl')).read_text()
        self.assertNotIn('secret', spool)
        self.assertNotIn('rm x', spool)
        terminal = {'state': 'done', 'summary': 'Turn ended', 'completion_confirmed': True, 'activity_confirmed': False}
        self.assertEqual('running', self.hooks.observe(self.session, terminal)['state'])
        self.fire(hook_event_name='PermissionRequest', tool_name='Bash', tool_input={'command': 'rm x'})
        waiting = self.hooks.observe(self.session, {**terminal, 'state': 'unknown'})
        self.assertEqual(('waiting', 'Needs approval in the agent'), (waiting['state'], waiting['summary']))
        self.assertEqual('toolu_9', self.hooks.pending_tool(self.session))
        menu = self.hooks.observe(self.session, {**terminal, 'state': 'waiting', 'summary': 'screen menu'}, menu=True)
        self.assertEqual('screen menu', menu['summary'])
        self.fire(hook_event_name='PostToolUse', tool_name='Bash', tool_use_id='toolu_9')
        self.assertIsNone(self.hooks.pending_tool(self.session))
        self.fire(hook_event_name='Stop', background_tasks=[])
        done = self.hooks.observe(self.session, {**terminal, 'state': 'unknown', 'completion_confirmed': False})
        self.assertEqual(('done', True), (done['state'], done['completion_confirmed']))
        spinner = self.hooks.observe(self.session, {**terminal, 'state': 'running', 'activity_confirmed': True})
        self.assertEqual('running', spinner['state'])
        # stale hooks hand back to the screen
        self.hooks.fresh = 0
        self.assertEqual('unknown', self.hooks.observe(self.session, {**terminal, 'state': 'unknown'})['state'])


class ServerOverlay(unittest.TestCase):
    """Hub.live_steps: approval as a row state, on hand-built hubs (no tmux, no runtime)."""

    def hub(self):
        from server import Hub
        hub = Hub.__new__(Hub)
        hub.claude_hooks = claude_hooks.ClaudeHooks('/nonexistent', enabled=False)
        hub.codex_steps = codex_stream.CodexSteps(enabled=False)
        return hub

    def rows(self, *specs):
        return [{'id': i, 'toolCallId': i, 'title': i, 'kind': 'execute', 'status': status, 'after': '', 'content': [],
                 'locations': [], '_meta': {'tool': tool}} for i, status, tool in specs]

    def test_claude_permission_menu_marks_the_newest_open_call(self):
        original = {'messages': [{'id': 'm1'}], 'steps': self.rows(('a', 'completed', 'Bash'), ('b', 'in_progress', 'Bash'))}
        menu = 'Do you want to proceed?\n❯ 1. Yes\n  2. No, and tell Claude what to do differently (esc)'
        agent = {'runtime': 'claude', 'live': True}
        self.hub().live_steps({'kind': 'local'}, agent, original, {'state': 'waiting'}, menu, None)
        self.assertEqual(['completed', 'pending_approval'], [row['status'] for row in original['steps']])
        question = {'messages': [], 'steps': self.rows(('q', 'in_progress', 'AskUserQuestion'))}
        self.hub().live_steps({'kind': 'local'}, agent, question, {'state': 'waiting'}, menu, None)
        self.assertEqual(('in_progress', 'input'), (question['steps'][0]['status'], question['steps'][0]['_meta']['waiting']))
        idle = {'messages': [], 'steps': self.rows(('c', 'in_progress', 'Bash'))}
        self.hub().live_steps({'kind': 'local'}, agent, idle, {'state': 'running'}, '● working', None)
        self.assertEqual('in_progress', idle['steps'][0]['status'])

    def test_codex_pending_approval_names_its_row(self):
        hub = self.hub()
        hub.approvals = unittest.mock.Mock()
        hub.approvals.waiting.return_value = [{'itemId': 'call_2', 'method': 'item/fileChange/requestApproval', 'command': None}]
        hub.native = unittest.mock.Mock(available=lambda: False)
        original = {'messages': [{'id': 'm1'}], 'binding': {'thread_id': 't'},
                    'steps': self.rows(('call_1', 'completed', 'exec_command'), ('call_2', 'in_progress', 'apply_patch'))}
        hub.live_steps({'kind': 'local'}, {'runtime': 'codex', 'live': True}, original, {'state': 'waiting'}, '', {'items': [{}]})
        self.assertEqual(['completed', 'pending_approval'], [row['status'] for row in original['steps']])


if __name__ == '__main__':
    unittest.main()
