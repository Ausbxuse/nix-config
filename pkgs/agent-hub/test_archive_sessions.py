"""Past-session list and resume (valerie's history picker), on synthetic logs only."""
import json
from pathlib import Path
import tempfile
import time
import unittest
import uuid
from unittest.mock import patch

import bridge
from archive import Archive
from server import Hub
from test_archive_http import ArchiveNodes


def codex_log(folder, project, prompts, stamp, native=None):
    native = native or str(uuid.uuid4())
    path = folder / ('rollout-' + stamp + '-' + native + '.jsonl')
    rows = [{'type': 'session_meta', 'payload': {'id': native, 'cwd': str(project)}}]
    for i, text in enumerate(prompts):
        rows.append({'timestamp': stamp[:10] + 'T10:00:%02dZ' % i, 'type': 'response_item',
                     'payload': {'type': 'message', 'role': 'user' if i % 2 == 0 else 'assistant',
                                 'content': [{'type': 'input_text' if i % 2 == 0 else 'output_text', 'text': text}]}})
    path.write_text(''.join(json.dumps(row) + '\n' for row in rows))
    return native, path


class SessionListTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.codex = self.root / 'sessions'; self.codex.mkdir()
        self.work = self.root / 'work'; (self.work / 'crate').mkdir(parents=True)
        self.sibling = self.root / 'work2'; self.sibling.mkdir()
        self.index = Archive(self.root / 'index', roots=[('codex', self.codex)])

    def tearDown(self):
        self.index.close(); self.temp.cleanup()

    def refresh(self):
        for i in range(100):
            if not self.index.refresh(discover=i == 0):
                return

    def test_newest_first_per_project_and_one_row_per_resumed_thread(self):
        old, _ = codex_log(self.codex, self.work, ['Spring never settles', 'It snaps now'], '2026-01-01T10-00-00')
        codex_log(self.codex, self.work / 'crate', ['Two spinners in the live row', 'Fixed'], '2026-01-02T10-00-00')
        codex_log(self.codex, self.sibling, ['Another project'], '2026-01-03T10-00-00')
        # a resumed Codex thread writes a second log for the same native id
        codex_log(self.codex, self.work, ['Spring never settles', 'Resumed', 'Again'], '2026-01-04T10-00-00', native=old)
        self.refresh()
        items = self.index.sessions(project=str(self.work))['items']
        self.assertEqual([(i['title'], i['native_id'] == old) for i in items],
                         [('Spring never settles', True), ('Two spinners in the live row', False)])
        self.assertEqual(items[0]['messages'], 3)
        self.assertGreater(items[0]['updated'], items[1]['updated'])
        self.assertEqual(items[0]['prompt'], 'Spring never settles')
        self.assertEqual(len(self.index.sessions()['items']), 3)
        self.assertEqual(self.index.sessions(project=str(self.work) + '/')['items'], items)
        for bad in ('relative', '/x\n', 7):
            with self.assertRaises(bridge.BridgeError):
                self.index.sessions(project=bad)

    def test_resume_target_and_commands(self):
        native, path = codex_log(self.codex, self.work, ['Resume me', 'Ok'], '2026-01-01T10-00-00')
        self.refresh()
        key = self.index.sessions()['items'][0]['session']
        self.assertEqual(self.index.resume_target(key), {'runtime': 'codex', 'native_id': native, 'cwd': str(self.work), 'title': 'Resume me'})
        self.assertEqual(bridge.resume_command('codex', native), ['codex', 'resume', native])
        self.assertEqual(bridge.resume_command('claude', native, '/s.json', True), ['claude', '--resume', native, '--settings', '/s.json'])
        self.assertEqual(bridge.resume_command('claude', native, '/s.json', False), ['claude', '--resume', native])
        for runtime, ident in (('claude', 'x; rm -rf /'), ('bash', native)):
            with self.assertRaises(bridge.BridgeError):
                bridge.resume_command(runtime, ident)
        path.unlink(); self.index.discover()
        with self.assertRaises(bridge.BridgeError):
            self.index.resume_target(key)
        with self.assertRaises(bridge.BridgeError):
            self.index.resume_target('../' + key)


class ResumeActionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        with patch.object(Hub, 'save_connection'):
            self.hub = Hub(self.root / 'hub')
        self.logs = self.root / 'logs'; self.logs.mkdir()
        self.project = self.root / 'project'; self.project.mkdir()
        self.hub.archive.roots = [('codex', self.logs)]
        self.native, _ = codex_log(self.logs, self.project, ['Spring never settles', 'Snaps'], '2026-01-01T10-00-00')
        while self.hub.archive.refresh(discover=True):
            pass
        self.key = self.hub.archive.sessions()['items'][0]['session']
        self.local = {'id': 'local', 'label': 'razy', 'kind': 'local'}
        self.agent = {'id': 'local:%5:1:@1:1', 'pane': '%5', 'state': 'done', 'live': True, 'title': 'valerie'}
        self.hub.connections['local'] = dict(config=self.local, agents=[self.agent], status='online', error='', last_seen=time.time())

    def tearDown(self):
        self.hub.close(); self.temp.cleanup()

    def test_new_window_when_no_agent_is_given(self):
        with patch.object(bridge, 'run', return_value='%9\n') as run:
            result = self.hub.action({'type': 'resume', 'session': self.key})
        self.assertEqual(result['launched'], {'pane': '%9', 'session': 'main', 'connection_id': 'local'})
        self.assertFalse(result['replaced'])
        window = next(c.args[1] for c in run.call_args_list if c.args[1][0] in ('new-window', 'new-session'))
        self.assertEqual(window[-1], 'codex resume ' + self.native)
        self.assertIn(str(self.project), window)
        options = run.call_args_list[-1].args[1]
        self.assertIn('idle', options); self.assertIn('Spring never settles', options)

    def test_in_place_of_a_finished_agent_and_never_a_working_one(self):
        with patch.object(bridge, 'run', return_value='') as run, patch.object(bridge, 'verify_agent', return_value=self.agent):
            result = self.hub.action({'type': 'resume', 'session': self.key, 'agent_id': self.agent['id']})
        self.assertTrue(result['replaced'])
        self.assertEqual(run.call_args_list[0].args[1], ['respawn-pane', '-k', '-t', '%5', '-c', str(self.project), 'codex resume ' + self.native])
        self.agent['state'] = 'running'
        with patch.object(bridge, 'run') as run, self.assertRaises(bridge.BridgeError):
            self.hub.action({'type': 'resume', 'session': self.key, 'agent_id': self.agent['id']})
        run.assert_not_called()
        with patch.object(bridge, 'run') as run, self.assertRaises(bridge.BridgeError):
            self.hub.action({'type': 'resume', 'session': self.key, 'host': 'elsewhere'})
        run.assert_not_called()


class SessionsHTTPTests(unittest.TestCase):
    def setUp(self):
        self.nodes = ArchiveNodes()
        self.nodes.seed('controller', ['Controller work'])
        self.path, self.project = self.nodes.seed('worker', ['Worker work'])

    def tearDown(self):
        self.nodes.close()

    def test_controller_lists_every_host_and_a_project(self):
        every = self.nodes.get('controller', '/api/archive/sessions')
        self.assertEqual({i['host'] for i in every['items']}, {'controller', 'worker'})
        self.assertEqual(every['unavailable'], [])
        one = self.nodes.get('controller', '/api/archive/sessions', project=str(self.project))
        self.assertEqual([(i['host'], i['cwd']) for i in one['items']], [('worker', str(self.project))])
        self.assertTrue(one['items'][0]['key'].startswith('worker:'))
        local = self.nodes.get('worker', '/api/archive/sessions')
        self.assertEqual({i['host'] for i in local['items']}, {'worker'})


if __name__ == '__main__':
    unittest.main()
