"""Claude Code subagents on their Agent/Task step: a foreground run's totals, a
background run followed through its own log (subagents/agent-<id>.jsonl, sidechain
records) until its <task-notification>. Synthetic records in Claude Code's shape."""

import json
from pathlib import Path
import tempfile
import unittest

import steps
from transcripts import Transcripts

AGENT = 'a1b2c3d4e5f60718'


def record(role, *parts, **extra):
    return {'type': role, 'uuid': extra.pop('uuid', ''), 'timestamp': extra.pop('timestamp', '2026-12-01T10:00:00Z'),
            'cwd': '/w', 'sessionId': 's', 'message': {'role': role, 'content': list(parts)}, **extra}


def side(role, *parts, at='2026-12-01T10:00:10Z'):
    return {**record(role, *parts, timestamp=at), 'isSidechain': True, 'agentId': AGENT}


class Subagents(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        (root / 'projects' / 'p' / 's' / 'subagents').mkdir(parents=True)
        self.log = root / 'projects' / 'p' / 's.jsonl'
        self.sub = root / 'projects' / 'p' / 's' / 'subagents' / f'agent-{AGENT}.jsonl'
        self.transcripts = Transcripts(root=root / 'sessions', claude_root=root / 'projects')

    def write(self, path, records):
        with open(path, 'a') as file:
            for item in records:
                file.write(json.dumps(item) + '\n')

    def steps(self):
        _, messages = self.transcripts.read_claude(self.log)
        return {s['id']: s for s in self.transcripts.structured(self.log, 'claude', False, messages, messages)['steps']}

    def test_foreground_run_keeps_its_totals(self):
        self.write(self.log, [record('user', {'type': 'text', 'text': 'look around'}, uuid='u1'),
                              record('assistant', {'type': 'tool_use', 'id': 'toolu_f', 'name': 'Agent',
                                                   'input': {'description': 'Map the module', 'subagent_type': 'Explore', 'prompt': 'p'}}),
                              record('user', {'type': 'tool_result', 'tool_use_id': 'toolu_f', 'content': [{'type': 'text', 'text': 'It has two parts.'}]},
                                     toolUseResult={'status': 'completed', 'agentId': AGENT, 'agentType': 'Explore', 'totalToolUseCount': 5,
                                                    'totalTokens': 7300, 'totalDurationMs': 41000})])
        step = self.steps()['toolu_f']
        self.assertEqual(('completed', 'Map the module'), (step['status'], step['title']))
        self.assertEqual({'id': AGENT, 'type': 'Explore', 'state': 'completed', 'tools': 5, 'tokens': 7300, 'ms': 41000}, step['_meta']['subagent'])

    def test_a_notice_with_only_the_task_id_settles_its_run(self):
        # some notices name the agent by its task id alone (no tool-use-id)
        state = {'steps': {'toolu_x': {'_meta': {'tool': 'Agent', 'subagent': {'id': AGENT, 'state': 'running'}}, 'status': 'in_progress'}}}
        steps.claude_notice(f'<task-notification><task-id>{AGENT}</task-id><status>completed</status></task-notification>', state)
        self.assertEqual(('completed', 'completed'), (state['steps']['toolu_x']['status'], state['steps']['toolu_x']['_meta']['subagent']['state']))

    def test_background_run_is_followed_until_its_notification(self):
        self.write(self.log, [record('user', {'type': 'text', 'text': 'look around'}, uuid='u1'),
                              record('assistant', {'type': 'tool_use', 'id': 'toolu_b', 'name': 'Agent',
                                                   'input': {'description': 'Measure it', 'subagent_type': 'general-purpose', 'prompt': 'p', 'run_in_background': True}}),
                              record('user', {'type': 'tool_result', 'tool_use_id': 'toolu_b', 'content': 'Async agent launched successfully.'},
                                     toolUseResult={'status': 'async_launched', 'agentId': AGENT, 'agentType': 'general-purpose'}),
                              record('assistant', {'type': 'text', 'text': 'It runs; I will wait.'}, uuid='a1')])
        self.write(self.sub, [side('user', {'type': 'text', 'text': 'p'}),
                              side('assistant', {'type': 'tool_use', 'id': 'x1', 'name': 'Read', 'input': {'file_path': '/w/a.rs'}}),
                              side('user', {'type': 'tool_result', 'tool_use_id': 'x1', 'content': 'fn a() {}'}),
                              side('assistant', {'type': 'tool_use', 'id': 'x2', 'name': 'Bash', 'input': {'command': 'cargo test'}})])
        step = self.steps()['toolu_b']
        sub = step['_meta']['subagent']
        self.assertEqual(('in_progress', 'running', 2, 'cargo test'), (step['status'], sub['state'], sub['tools'], sub['activity']))
        self.assertEqual([('Read /w/a.rs', 'completed'), ('cargo test', 'in_progress')], [(r['title'], r['status']) for r in sub['recent']])
        # its turn ends: the subagent is not settled with it
        steps.settle({'steps': {'toolu_b': step}}, 'completed')
        self.assertEqual('in_progress', step['status'])
        note = ('<task-notification>\n<task-id>' + AGENT + '</task-id>\n<tool-use-id>toolu_b</tool-use-id>\n<status>completed</status>\n'
                '<summary>Agent "Measure it" completed</summary>\n<result>Idle at 0 frames.</result>\n'
                '<usage><subagent_tokens>9100</subagent_tokens><tool_uses>6</tool_uses><duration_ms>64000</duration_ms></usage>\n</task-notification>')
        self.write(self.log, [{'type': 'queue-operation', 'operation': 'enqueue', 'timestamp': '2026-12-01T10:01:05Z', 'sessionId': 's', 'content': note}])
        step = self.steps()['toolu_b']
        sub = step['_meta']['subagent']
        self.assertEqual(('completed', 'completed', 6, 9100, 64000, ''), (step['status'], sub['state'], sub['tools'], sub['tokens'], sub['ms'], sub['activity']))
        self.assertEqual('Idle at 0 frames.', step['content'][0]['content']['text'])

    def test_a_subagent_resumed_by_send_message_is_followed_again(self):
        # the real shape (his coordinator, 2026-12-06): a background run hands back,
        # then SendMessage resumes it ("Resuming agent …"); before, its step stayed
        # completed with the first run's totals while it worked on
        self.write(self.log, [record('user', {'type': 'text', 'text': 'look around'}, uuid='u1'),
                              record('assistant', {'type': 'tool_use', 'id': 'toolu_b', 'name': 'Agent',
                                                   'input': {'description': 'Subagent progress in rail + bar', 'model': 'opus', 'run_in_background': 'true', 'prompt': 'p'}}),
                              record('user', {'type': 'tool_result', 'tool_use_id': 'toolu_b', 'content': 'Async agent launched successfully.'},
                                     toolUseResult={'status': 'async_launched', 'agentId': AGENT, 'agentType': ''})])
        self.write(self.sub, [side('user', {'type': 'text', 'text': 'p'}),
                              side('assistant', {'type': 'tool_use', 'id': 'x1', 'name': 'Read', 'input': {'file_path': '/w/a.rs'}}),
                              side('user', {'type': 'tool_result', 'tool_use_id': 'x1', 'content': 'fn a() {}'})])
        note = lambda tools, at: {'type': 'queue-operation', 'operation': 'enqueue', 'timestamp': at, 'sessionId': 's', 'content': (
            '<task-notification>\n<task-id>' + AGENT + '</task-id>\n<status>completed</status>\n<result>Done.</result>\n'
            f'<usage><subagent_tokens>9100</subagent_tokens><tool_uses>{tools}</tool_uses><duration_ms>64000</duration_ms></usage>\n</task-notification>')}
        self.write(self.log, [note(1, '2026-12-01T10:01:00Z')])
        self.assertEqual('completed', self.steps()['toolu_b']['_meta']['subagent']['state'])
        result = {'success': True, 'message': 'Resuming agent a1b2c3d', 'resumedAgentId': AGENT, 'revivedAgentId': AGENT,
                  'pin': {'id': AGENT, 'name': AGENT, 'ref': '93c135'}}
        self.write(self.log, [record('assistant', {'type': 'tool_use', 'id': 'toolu_s', 'name': 'SendMessage',
                                                   'input': {'to': AGENT, 'summary': 'Next: the hub', 'message': 'One more.'}}, timestamp='2026-12-01T10:02:00Z'),
                              record('user', {'type': 'tool_result', 'tool_use_id': 'toolu_s', 'content': [{'type': 'text', 'text': json.dumps(result, separators=(',', ':'))}]},
                                     toolUseResult=result, timestamp='2026-12-01T10:02:01Z')])
        self.write(self.sub, [side('user', {'type': 'text', 'text': 'One more.'}, at='2026-12-01T10:02:02Z'),
                              side('assistant', {'type': 'tool_use', 'id': 'x2', 'name': 'Bash', 'input': {'command': 'python3 -m unittest test_subagents'}}, at='2026-12-01T10:02:10Z')])
        step = self.steps()['toolu_b']
        sub = step['_meta']['subagent']
        # running again, its log followed: the new call counts and is what it does now
        self.assertEqual(('in_progress', 'running', 2, 'python3 -m unittest test_subagents', '2026-12-01T10:02:01Z'),
                         (step['status'], sub['state'], sub['tools'], sub['activity'], step['updated']))
        # its next hand-back settles it again
        self.write(self.log, [note(2, '2026-12-01T10:05:00Z')])
        step = self.steps()['toolu_b']
        self.assertEqual(('completed', 'completed', 2), (step['status'], step['_meta']['subagent']['state'], step['_meta']['subagent']['tools']))

    def test_a_refused_or_unknown_send_message_reopens_nothing(self):
        state = {'steps': {'toolu_b': {'_meta': {'tool': 'Agent', 'subagent': {'id': AGENT, 'state': 'completed'}}, 'status': 'completed'},
                           'toolu_s': {'_meta': {'tool': 'SendMessage'}, 'rawInput': {'to': AGENT}, 'status': 'completed'}}}
        steps.subagent_resumed(state, state['steps']['toolu_s'], {'success': False}, '{"success":false}')
        other = {'_meta': {'tool': 'SendMessage'}, 'rawInput': {'to': 'uds:/run/user/1000/cc-socks/1.sock'}}
        steps.subagent_resumed(state, other, {'success': True}, '{"success":true}')
        self.assertEqual('completed', state['steps']['toolu_b']['_meta']['subagent']['state'])

    def launch(self):
        self.write(self.log, [record('user', {'type': 'text', 'text': 'look around'}, uuid='u1'),
                              record('assistant', {'type': 'tool_use', 'id': 'toolu_t', 'name': 'Agent',
                                                   'input': {'description': 'Port it', 'subagent_type': 'general-purpose', 'prompt': 'p', 'run_in_background': True}}),
                              record('user', {'type': 'tool_result', 'tool_use_id': 'toolu_t', 'content': 'Async agent launched successfully.'},
                                     toolUseResult={'status': 'async_launched', 'agentId': AGENT, 'agentType': 'general-purpose'})])

    def todo(self, identity, *rows):
        return side('assistant', {'type': 'tool_use', 'id': identity, 'name': 'TodoWrite', 'input': {'todos': [
            {'content': content, 'activeForm': active, 'status': status} for content, active, status in rows]}})

    def test_a_running_subagent_reports_its_newest_todo_list(self):
        self.launch()
        self.write(self.sub, [side('user', {'type': 'text', 'text': 'p'}),
                              self.todo('t1', ('Read the code', 'Reading the code', 'in_progress'), ('Write tests', 'Writing tests', 'pending'),
                                        ('Fix it', 'Fixing it', 'pending')),
                              side('user', {'type': 'tool_result', 'tool_use_id': 't1', 'content': 'ok'}),
                              self.todo('t2', ('Read the code', 'Reading the code', 'completed'), ('Write tests', 'Writing tests', 'completed'),
                                        ('Fix it', 'Fixing it', 'in_progress'), ('Run the suite', 'Running the suite', 'pending')),
                              side('user', {'type': 'tool_result', 'tool_use_id': 't2', 'content': 'ok'}),
                              side('assistant', {'type': 'tool_use', 'id': 'x1', 'name': 'Read', 'input': {'file_path': '/w/a.rs'}})])
        sub = self.steps()['toolu_t']['_meta']['subagent']
        self.assertEqual((2, 4, 'Fixing it', 'Read /w/a.rs'), (sub['todo_done'], sub['todo_total'], sub['todo_current'], sub['activity']))

    def test_no_todo_list_means_no_progress_fields(self):
        self.launch()
        self.write(self.sub, [side('user', {'type': 'text', 'text': 'p'}),
                              side('assistant', {'type': 'tool_use', 'id': 'x1', 'name': 'Read', 'input': {'file_path': '/w/a.rs'}})])
        sub = self.steps()['toolu_t']['_meta']['subagent']
        self.assertEqual('Read /w/a.rs', sub['activity'])
        self.assertFalse({'todo_done', 'todo_total', 'todo_current'} & set(sub))

    def test_todo_progress_without_an_item_in_progress(self):
        self.assertEqual({'todo_done': 1, 'todo_total': 2, 'todo_current': ''},
                         steps.subagent_todos([{'content': 'a', 'status': 'completed'}, {'content': 'b', 'status': 'pending'}]))
        self.assertEqual('b', steps.subagent_todos([{'content': 'b', 'status': 'in_progress'}])['todo_current'])


if __name__ == '__main__':
    unittest.main()
