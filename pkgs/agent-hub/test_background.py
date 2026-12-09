import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock

import background
import server


def use(tool_id, command, background_run=True, name='Bash', stamp='2026-12-08T10:00:00Z', **extra):
    given = {'command': command, 'description': 'desc ' + command, 'run_in_background': background_run, **extra}
    return {'type': 'assistant', 'timestamp': stamp, 'message': {'role': 'assistant', 'content': [
        {'type': 'tool_use', 'id': tool_id, 'name': name, 'input': given}]}}


def result(tool_id, task, output):
    return {'type': 'user', 'message': {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': tool_id, 'content':
            f'Command running in background with ID: {task}. Output is being written to: {output}'}]}}


def notice(task, status, code=None, stamp='2026-12-08T10:05:00Z'):
    summary = f'Background command "x" {status}' + (f' (exit code {code})' if code is not None else '')
    return {'type': 'user', 'timestamp': stamp, 'message': {'role': 'user', 'content':
            f'<task-notification>\n<task-id>{task}</task-id>\n<status>{status}</status>\n<summary>{summary}</summary>\n</task-notification>'}}


class BackgroundShells(unittest.TestCase):
    def setUp(self):
        root = Path(f'/tmp/claude-{os.getuid()}')
        root.mkdir(mode=0o700, exist_ok=True)
        self.tasks = Path(tempfile.mkdtemp(dir=root, prefix='hub-test-'))
        self.outside = Path(tempfile.mkdtemp(prefix='hub-test-outside-'))
        self.addCleanup(shutil.rmtree, self.tasks)
        self.addCleanup(shutil.rmtree, self.outside)
        self.transcript = self.tasks / 'session.jsonl'

    def write(self, *records):
        self.transcript.write_text('\n'.join(json.dumps(record) for record in records) + '\n')
        return str(self.transcript)

    def test_running_shell_is_listed_with_its_tail(self):
        output = self.tasks / 'b1.output'
        output.write_text(''.join(f'line {i}\n' for i in range(100)) + '\x1b[31mred\x1b[0m done\n')
        shells = background.shells(self.write(use('t1', 'npm run build'), result('t1', 'b1', output)))
        self.assertEqual(len(shells), 1)
        shell = shells[0]
        self.assertEqual((shell['id'], shell['state'], shell['command'], shell['description']), ('b1', 'running', 'npm run build', 'desc npm run build'))
        lines = shell['tail'].split('\n')
        self.assertEqual(len(lines), background.TAIL_LINES)
        self.assertEqual(lines[-1], 'red done')
        self.assertEqual(shell['bytes'], output.stat().st_size)
        self.assertEqual(shell['updated_at'], output.stat().st_mtime)
        self.assertEqual(background.running(str(self.transcript)), 1)

    def test_tail_is_read_from_the_end_within_the_byte_cap(self):
        output = self.tasks / 'big.output'
        output.write_text('x' * 50_000 + '\nlast\n')
        shell = background.shells(self.write(use('t1', 'yes'), result('t1', 'big', output)))[0]
        self.assertLessEqual(len(shell['tail']), background.TAIL_BYTES)
        self.assertTrue(shell['tail'].endswith('last'))

    def test_task_notification_completes_with_exit_code_and_running_sort_first(self):
        first, second = self.tasks / 'b1.output', self.tasks / 'b2.output'
        first.write_text('ok\n')
        second.write_text('still\n')
        shells = background.shells(self.write(
            use('t1', 'make test'), result('t1', 'b1', first),
            use('t2', 'sleep 100', stamp='2026-12-08T09:00:00Z'), result('t2', 'b2', second),
            notice('b1', 'failed', 2)))
        self.assertEqual([shell['id'] for shell in shells], ['b2', 'b1'])
        self.assertEqual((shells[1]['state'], shells[1]['exit_code']), ('failed', 2))
        self.assertNotIn('exit_code', shells[0])

    def test_completed_and_task_stop(self):
        first, second = self.tasks / 'b1.output', self.tasks / 'b2.output'
        first.write_text('')
        second.write_text('')
        shells = background.shells(self.write(
            use('t1', 'a'), result('t1', 'b1', first), notice('b1', 'completed', 0),
            use('t2', 'b', stamp='2026-12-08T11:00:00Z'), result('t2', 'b2', second),
            use('t3', '', name='TaskStop', background_run=False, task_id='b2')))
        states = {shell['id']: (shell['state'], shell.get('exit_code')) for shell in shells}
        self.assertEqual(states, {'b1': ('completed', 0), 'b2': ('killed', None)})
        self.assertEqual(background.running(str(self.transcript)), 0)

    def test_foreground_bash_is_not_listed(self):
        self.assertEqual(background.shells(self.write(use('t1', 'ls', background_run=False))), [])

    def test_output_outside_claude_tmp_is_refused(self):
        secret = self.outside / 'secret.output'
        secret.write_text('do not read\n')
        link = self.tasks / 'link.output'
        link.symlink_to(secret)
        shells = background.shells(self.write(use('t1', 'a'), result('t1', 'b1', secret), use('t2', 'b'), result('t2', 'b2', link)))
        self.assertEqual(len(shells), 2)
        for shell in shells:
            self.assertTrue(shell['refused'])
            self.assertEqual(shell['tail'], '')

    def test_no_session_is_empty(self):
        self.assertEqual(background.shells(None), [])
        self.assertEqual(background.shells(str(self.tasks / 'missing.jsonl')), [])

    def test_hub_endpoint_uses_the_agents_own_session(self):
        output = self.tasks / 'b1.output'
        output.write_text('hello\n')
        path = self.write(use('t1', 'serve'), result('t1', 'b1', output))
        hub = mock.Mock()
        hub.lookup.return_value = ({'kind': 'local'}, {'id': 'a', 'runtime': 'claude'})
        hub.transcripts.claude_sessions.binding.return_value = {'path': path, 'session': 's'}
        self.assertEqual([shell['id'] for shell in server.Hub.background(hub, 'a')], ['b1'])
        hub.transcripts.claude_sessions.binding.return_value = None
        self.assertEqual(server.Hub.background(hub, 'a'), [])
        hub.lookup.return_value = ({'kind': 'local'}, {'id': 'a', 'runtime': 'codex'})
        self.assertEqual(server.Hub.background(hub, 'a'), [])


if __name__ == '__main__':
    unittest.main()
