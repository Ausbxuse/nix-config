import os
import unittest
from unittest.mock import patch

import bridge
import server

LOCAL = {"id": "razy", "kind": "local", "label": "razy"}
INTERRUPTED = "❯ fix the build\n  ⎿  Interrupted · What should Claude do instead?\n\n❯ \n"


class TellTmuxTests(unittest.TestCase):
    def setUp(self):
        self.hub = server.Hub.__new__(server.Hub)

    def tell(self, agent, reported, screen=""):
        with patch.object(bridge, "set_state") as set_state, patch.object(bridge, "run") as run:
            self.hub.tell_tmux(LOCAL, {"pane": "%1", "id": "a", "live": True, **agent}, reported, screen)
        return set_state, run

    def test_an_agent_without_hooks_gets_what_the_scan_saw(self):
        set_state, _ = self.tell({"runtime": "codex", "state": "done", "summary": "Turn ended"}, "running")
        set_state.assert_called_once_with(LOCAL, "%1", "done", "Turn ended")

    def test_nothing_is_written_when_tmux_already_agrees_or_the_state_is_unknown(self):
        set_state, _ = self.tell({"runtime": "codex", "state": "running", "summary": "Working"}, "running")
        set_state.assert_not_called()
        set_state, _ = self.tell({"runtime": "codex", "state": "unknown", "summary": "?"}, "running")
        set_state.assert_not_called()

    def test_a_claude_with_hooks_is_told_only_of_an_interrupt(self):
        hooked = {"runtime": "claude", "hook_pid": str(os.getpid()), "state": "done", "summary": "Turn ended"}
        set_state, _ = self.tell(hooked, "running")
        set_state.assert_not_called()
        set_state, _ = self.tell(hooked, "running", INTERRUPTED)
        set_state.assert_called_once_with(LOCAL, "%1", "interrupted", "Interrupted")
        set_state, _ = self.tell(hooked, "blocked", INTERRUPTED)
        set_state.assert_not_called()

    def test_a_dead_hook_is_forgotten_and_the_scan_speaks_for_it(self):
        set_state, run = self.tell({"runtime": "claude", "hook_pid": "999999999", "state": "done", "summary": "Turn ended"}, "running")
        run.assert_called_once_with(LOCAL, ["set-option", "-wu", "-t", "%1", "@agent-hook-pid"])
        set_state.assert_called_once_with(LOCAL, "%1", "done", "Turn ended")

    def test_other_hosts_and_exited_agents_are_left_alone(self):
        with patch.object(bridge, "set_state") as set_state:
            self.hub.tell_tmux({"id": "t", "kind": "ssh", "label": "t"}, {"pane": "%1", "live": True, "runtime": "codex", "state": "done"}, "running", "")
            self.hub.tell_tmux(LOCAL, {"pane": "%1", "live": False, "runtime": "codex", "state": "done"}, "running", "")
        set_state.assert_not_called()


if __name__ == "__main__":
    unittest.main()
