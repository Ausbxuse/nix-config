"""Editing an earlier message through Claude Code's rewind list, on fake screens."""
import unittest
from unittest.mock import patch

import bridge
import rewind

HEAD = 'Rewind\nRestore the code and/or conversation to the point before\n\n'


def listing(rows, at):
    """The rewind list with row [at] highlighted ("(current)" is the last row)."""
    out = [('❯ ' if i == at else '  ') + r for i, r in enumerate(rows)]
    return HEAD + '\n'.join(out) + '\n'


class Fake:
    """The pane: Up moves the highlight up from "(current)"; other keys are recorded."""
    def __init__(self, rows):
        self.rows, self.at, self.sent = rows + ['(current)'], len(rows), []

    def screen(self, connection, pane):
        return listing(self.rows, self.at)

    def keys(self, connection, pane, *names):
        for n in names:
            if n == 'Up':
                self.at = max(0, self.at - 1)
            self.sent.append(n)


class ClimbTest(unittest.TestCase):
    def climb(self, rows, was, nth):
        f = Fake(rows)
        with patch.object(rewind, 'screen', f.screen), patch.object(rewind, 'keys', f.keys), patch.object(rewind.time, 'sleep'):
            return rewind.climb('c', '%1', was, nth), f

    ROWS = ['fix the spring', 'run the tests', 'ok', 'run the tests', 'ship it']

    def test_last_is_one_up(self):
        row, f = self.climb(self.ROWS, 'ship it', 0)
        self.assertEqual(row, 'ship it')
        self.assertEqual(f.sent, ['Up'])

    def test_an_earlier_message_is_climbed_to(self):
        row, f = self.climb(self.ROWS, 'fix the spring', 0)
        self.assertEqual(row, 'fix the spring')
        self.assertEqual(f.sent.count('Up'), 5)
        self.assertEqual(f.at, 0)

    def test_repeats_count_from_the_last(self):
        _, f = self.climb(self.ROWS, 'run the tests', 0)
        self.assertEqual(f.at, 3)
        _, f = self.climb(self.ROWS, 'run the tests', 1)
        self.assertEqual(f.at, 1)

    def test_a_cut_row_matches(self):
        row, _ = self.climb(['a very long message about the spring that goes on…', 'next'], 'a very long message about the spring that goes on and on', 0)
        self.assertTrue(row.startswith('a very long'))

    def test_missing_message_gives_none_at_the_top(self):
        row, f = self.climb(self.ROWS, 'never said', 0)
        self.assertIsNone(row)
        self.assertEqual(f.at, 0)

    def test_too_many_repeats_gives_none(self):
        row, _ = self.climb(self.ROWS, 'ship it', 1)
        self.assertIsNone(row)


class EditAtTest(unittest.TestCase):
    def test_bad_nth_or_missing_was_is_refused_before_touching_the_pane(self):
        with patch.object(bridge, 'verify_agent', side_effect=AssertionError('touched')):
            with self.assertRaises(bridge.BridgeError):
                rewind.edit_at({}, {}, 'x', 'new', -1)
            with self.assertRaises(bridge.BridgeError):
                rewind.edit_at({}, {}, '', 'new', 0)

    def test_a_message_not_in_the_list_leaves_the_menu_closed_and_changes_nothing(self):
        f = Fake(['one', 'two'])
        agent = {'runtime': 'claude', 'pane': '%1'}
        with patch.object(bridge, 'verify_agent', return_value=agent), \
             patch.object(bridge, 'classify', return_value=('idle',)), \
             patch.object(bridge, 'capture', return_value=''), patch.object(bridge, 'capture_terminal', return_value=''), \
             patch.object(rewind.claude_models, 'empty_editor', return_value=True), \
             patch.object(bridge, 'paste') as paste, \
             patch.object(rewind, 'screen', f.screen), patch.object(rewind, 'keys', f.keys), patch.object(rewind.time, 'sleep'):
            with self.assertRaises(bridge.BridgeError):
                rewind.edit_at({}, {}, 'never said', 'new', 0)
        paste.assert_not_called()
        self.assertNotIn('Enter', f.sent)
        self.assertIn('Escape', f.sent)


if __name__ == '__main__':
    unittest.main()
