"""Native terminal colours; all terminal writes use an isolated tmux server."""
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import bridge
from server import Hub
from test_hub import row


class TerminalCaptureTests(unittest.TestCase):
    def test_large_capture_is_recaptured_instead_of_cutting_off_its_style(self):
        with patch.object(bridge, 'run', side_effect=['x' * (2 * 1024 * 1024 + 1), '\x1b[31mred']) as run:
            self.assertEqual(bridge.capture_terminal({'kind': 'local'}, '%1', 2000), '\x1b[31mred')
        self.assertEqual([call.args[1][-1] for call in run.call_args_list], ['-2000', '-1000'])
        self.assertTrue(all('-e' in call.args[1] for call in run.call_args_list))

    def test_terminal_only_adds_styles_when_requested_and_does_not_mutate_reader_cache(self):
        connection = {'id': 'fixture', 'kind': 'local', 'label': 'Fixture'}
        agent = bridge.parse_panes(row(), connection)[0]
        with tempfile.TemporaryDirectory() as directory, patch.object(Hub, 'save_connection'):
            hub = Hub(directory)
            try:
                with patch.object(bridge, 'capture', return_value='plain'), \
                        patch.object(hub.transcripts, 'match', return_value={}), \
                        patch.object(hub, 'agent_observation', return_value={}), \
                        patch.object(hub, 'session_hints', return_value=[]), \
                        patch.object(bridge, 'capture_terminal', return_value='\x1b[31mplain') as raw, \
                        patch.object(bridge, 'pane_size', return_value=[80, 24]), \
                        patch.object(bridge, 'terminal_theme', return_value='light') as theme:
                    self.assertNotIn('terminal', hub.local_preview(connection, agent, True))
                    raw.assert_not_called()
                    value = hub.local_preview(connection, agent, True, True)
                    self.assertEqual(value['text'], 'plain')
                    self.assertEqual(value['terminal'], {'ansi': '\x1b[31mplain', 'size': [80, 24], 'theme': 'light'})
                    self.assertNotIn('terminal', hub.local_preview(connection, agent, True))
                    hub.local_preview(connection, agent, False, True)
                    theme.assert_called_once_with(connection)
            finally:
                hub.close()

    @unittest.skipUnless(shutil.which('tmux'), 'tmux is required')
    def test_isolated_tmux_preserves_truecolour_backgrounds_and_text_attributes(self):
        with tempfile.TemporaryDirectory() as directory:
            socket = str(Path(directory) / 'tmux.sock')
            script = Path(directory) / 'colours.py'
            script.write_text("import time\nprint('\\x1b[1;31mred bold\\x1b[0m normal', flush=True)\n"
                              "print('\\x1b[38;2;137;180;250;48;2;51;53;62mRGB background\\x1b[0m', flush=True)\n"
                              "print('\\x1b[2mdim\\x1b[0m done', flush=True)\ntime.sleep(30)\n")
            connection = {'kind': 'local', 'socket': socket}
            env = {k: v for k, v in os.environ.items() if k not in ('TMUX', 'TMUX_PANE')}
            command = ['tmux', '-S', socket, '-f', '/dev/null', 'new-session', '-d', '-x', '90', '-y', '24',
                       shlex.join([sys.executable, str(script)])]
            try:
                subprocess.run(command, env=env, check=True, capture_output=True)
                pane = bridge.run(connection, ['list-panes', '-F', '#{pane_id}']).strip()
                deadline = time.monotonic() + 3
                while True:
                    text = bridge.capture_terminal(connection, pane)
                    if 'done' in text:
                        break
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(.02)
                self.assertIn('\x1b[1m', text)
                self.assertIn('\x1b[31m', text)
                self.assertIn('38;2;137;180;250', text)
                self.assertIn('48;2;51;53;62', text)
                self.assertIn('\x1b[2m', text)
                self.assertNotIn('\x1b', bridge.capture(connection, pane))
                bridge.run(connection, ['set-environment', '-g', 'TMUX_COLOR_SCHEME', 'light'])
                self.assertEqual(bridge.terminal_theme(connection), 'light')
            finally:
                subprocess.run(['tmux', '-S', socket, 'kill-server'], env=env, capture_output=True)

    @unittest.skipUnless(shutil.which('tmux'), 'tmux is required')
    def test_one_call_captures_every_pane_and_a_missing_pane_fails_alone(self):
        with tempfile.TemporaryDirectory() as directory:
            socket = str(Path(directory) / 'tmux.sock')
            env = {k: v for k, v in os.environ.items() if k not in ('TMUX', 'TMUX_PANE')}
            base = ['tmux', '-S', socket, '-f', '/dev/null']
            try:
                for text in ('one\\n\\ntwo   \\n\\n', 'three\\n'):
                    action = ['new-session', '-d', '-x', '40', '-y', '6'] if 'one' in text else ['split-window', '-d']
                    subprocess.run(base + action + [f"printf '{text}'; seq 20; sleep 30"], env=env, check=True)
                first, second = bridge.run({'kind': 'local', 'socket': socket}, ['list-panes', '-F', '#{pane_id}']).split()
                time.sleep(.3)
                requests = [(first, 60), ('%999', 60), (second, 0), ('%999', 0), ('%998', 0), (first, 0), (second, 60)]
                real = subprocess.run
                # Over SSH the remote shell runs the joined command line: run it under sh here.
                remote = lambda command, **kwargs: real(['sh', '-c', command[-1]], **kwargs)
                for kind, runner in (('local', real), ('ssh', remote)):
                    connection = {'kind': kind, 'socket': socket, 'target': 'fixture'}
                    with patch.object(bridge.subprocess, 'run', side_effect=runner) as calls:
                        shots = bridge.captures(connection, requests)
                    self.assertEqual(calls.call_count, 3)
                    self.assertTrue(all(command.args[0][0] == ('ssh' if kind == 'ssh' else 'tmux') for command in calls.call_args_list))
                    for (pane, lines), shot in zip(requests, shots):
                        if pane.startswith('%99'):
                            self.assertIsInstance(shot, bridge.BridgeError)
                            self.assertIn(pane, str(shot))
                        else:
                            self.assertEqual(shot, bridge.capture({'kind': 'local', 'socket': socket}, pane, lines))
                    self.assertIn('one\n\ntwo\n', shots[0])
                    self.assertTrue(shots[6].startswith('three\n1\n'))
                self.assertEqual(bridge.captures({'kind': 'local', 'socket': socket}, []), [])
                with patch.object(bridge.subprocess, 'run', side_effect=subprocess.TimeoutExpired('tmux', 8)) as calls:
                    shots = bridge.captures({'kind': 'local', 'socket': socket}, requests)
                self.assertEqual(calls.call_count, 1)
                self.assertTrue(all(isinstance(shot, bridge.BridgeError) for shot in shots))
            finally:
                subprocess.run(base + ['kill-server'], env=env, capture_output=True)


if __name__ == '__main__':
    unittest.main()


class TerminalRowsCacheTest(unittest.TestCase):
    def test_same_screen_is_parsed_once(self):
        from unittest import mock
        import bridge
        screen = 'hello\n● Working… (3s · esc to interrupt)\n' + str(id(self))
        with mock.patch.object(bridge, '_parse_terminal_rows', wraps=bridge._parse_terminal_rows) as parse:
            first = bridge.terminal_rows(screen)
            for _ in range(5):
                self.assertEqual(bridge.terminal_rows(screen), first)
            bridge.terminal_content(screen)
            self.assertEqual(parse.call_count, 1)
            bridge.terminal_rows(screen + '\nmore')
            self.assertEqual(parse.call_count, 2)
        self.assertIsInstance(first, tuple)
