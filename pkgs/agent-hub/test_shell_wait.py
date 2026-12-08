import os
import unittest
from unittest.mock import patch

import bridge
from test_hub import row


CLAUDE_BASH = ("/run/current-system/sw/bin/zsh -c source /home/u/.claude/shell-snapshots/snapshot-zsh-1-x.sh 2>/dev/null || true "
               "&& { \\builtin unalias -- 'unsetenv'; } >/dev/null 2>&1 || true && eval 'python mix.py --robot '\"'\"'pt'\"'\"'' "
               "\\< /dev/null && pwd -P >| /tmp/claude-a130-cwd")


class ShellWaitTest(unittest.TestCase):
    """What an agent waits on: a command its tool runs under it, from the host's process table."""

    def table(self, *rows):
        return {pid: (parent, seconds, args) for pid, parent, seconds, args in rows}

    def test_claude_waits_on_its_bash_command(self):
        table = self.table(("100", "1", 9000, "claude"), ("200", "100", 964, CLAUDE_BASH))
        self.assertEqual(bridge.waiting_on(table, "100", "claude", 10_000), {"command": "python mix.py --robot 'pt'", "since": 9036})

    def test_a_short_command_hooks_and_servers_are_not_waits(self):
        table = self.table(("100", "1", 9000, "claude"), ("200", "100", 3, CLAUDE_BASH),
                           ("300", "100", 9000, "bash /home/u/.local/bin/tmux/claude-notify.sh"),
                           ("400", "100", 9000, "node /nix/store/x-mcp/server.js"))
        self.assertIsNone(bridge.waiting_on(table, "100", "claude", 10_000))

    def test_claude_under_a_shell_that_stays_in_front(self):
        table = self.table(("50", "1", 9000, "zsh -lc claude; exec zsh"), ("100", "50", 9000, "claude"), ("200", "100", 60, CLAUDE_BASH))
        self.assertEqual(bridge.waiting_on(table, "50", "claude", 10_000)["command"], "python mix.py --robot 'pt'")

    def test_codex_waits_on_its_exec(self):
        table = self.table(("100", "1", 9000, "codex"), ("200", "100", 30, "bash -lc cargo test --release"))
        self.assertEqual(bridge.waiting_on(table, "100", "codex", 10_000), {"command": "cargo test --release", "since": 9970})

    def test_the_longest_running_is_the_one(self):
        quick = CLAUDE_BASH.replace("python mix.py --robot '\"'\"'pt'\"'\"'", "ls")
        table = self.table(("100", "1", 9000, "claude"), ("200", "100", 20, quick), ("300", "100", 600, CLAUDE_BASH))
        self.assertEqual(bridge.waiting_on(table, "100", "claude", 10_000)["command"], "python mix.py --robot 'pt'")

    def test_foregrounds_come_from_the_same_process_table(self):
        panes = row(pid="100", command="claude")
        table = ("      1       0      -1  9000 /sbin/init\n    100       1     100  9000 claude\n"
                 "    200     100     100   964 " + CLAUDE_BASH + "\n")
        ps = ["ps", "-o", "pid=,tpgid=", "-p", "100"]
        connection = {"id": "c", "kind": "ssh", "label": "c", "target": "c"}  # (a local one reads /proc)
        with patch.object(bridge, "run", return_value=panes), patch.object(bridge, "run_command", side_effect=lambda c, command: table) as run:
            agent, = bridge.list_agents(connection)
        self.assertEqual((agent["foreground_pid"], agent["live"], agent["shell"]["command"]), ("100", True, "python mix.py --robot 'pt'"))
        self.assertNotIn(ps, [call.args[1] for call in run.call_args_list])
        # A host whose ps lacks those columns still gets them from ps -p.
        def fallback(c, command):
            if command == ps:
                return "  100   100\n"
            raise bridge.BridgeError("ps: unknown keyword")
        with patch.object(bridge, "run", return_value=panes), patch.object(bridge, "run_command", side_effect=fallback):
            agent, = bridge.list_agents(connection)
        self.assertEqual((agent["foreground_pid"], agent["live"], agent.get("shell")), ("100", True, None))

    def test_this_hosts_table_is_read_from_proc(self):
        with patch.object(bridge, "run_command") as run:
            table = bridge.processes({"id": "c", "kind": "local", "label": "c"})
            below = bridge.processes({"id": "c", "kind": "local", "label": "c"}, [str(os.getppid())], 1)
            children = bridge.shell_children({"id": "c", "kind": "local", "label": "c"})
        run.assert_not_called()
        parent, running, args, _ = table[str(os.getpid())]
        self.assertEqual(parent, str(os.getppid()))
        self.assertIn("python", args)
        self.assertGreaterEqual(running, 0)
        self.assertTrue(children[str(os.getppid())])
        # From a root down: the parent and this process under it, not the whole host.
        self.assertIn(str(os.getpid()), below)
        self.assertLess(len(below), len(table))


if __name__ == "__main__":
    unittest.main()
