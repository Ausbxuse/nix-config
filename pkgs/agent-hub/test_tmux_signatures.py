import os
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import bridge
from server import Hub

SOCKET = f"hubtest-{os.getpid()}"
INPLACE = "sleep 4; printf '\\0337\\033[1;1Hinplace-text\\0338'; sleep 600"


def tmux(*args):
    r = subprocess.run(["tmux", "-L", SOCKET, "-f", "/dev/null", *args], capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stderr
    return r.stdout


class SignatureScanTest(unittest.TestCase):
    def setUp(self):
        tmux("new-session", "-d", "-s", "t", "-x", "100", "-y", "30", "sh")
        tmux("new-window", "-d", "-t", "t:1", "sh")
        tmux("new-window", "-d", "-t", "t:2", "sh", "-c", INPLACE)
        self.socket = tmux("display-message", "-p", "#{socket_path}").strip()
        self.config = {"id": "sig", "kind": "local", "label": "here", "target": "", "socket": self.socket}

    def tearDown(self):
        # Only this private server; the last session gone, it exits.
        subprocess.run(["tmux", "-L", SOCKET, "kill-session", "-t", "t"], capture_output=True)

    def run_hub(self, body):
        with tempfile.TemporaryDirectory() as directory:
            hub = Hub(directory, poll_interval=.25)
            with hub.lock:
                hub.connections.clear()  # (its own poller of the default server then ends)
            hub.signature_scan = True
            panes = tmux("list-panes", "-a", "-F", "#{pane_id}").split()
            self.calls, self.lists, real_run = [], [], bridge.run

            def list_agents(config):
                live = tmux("list-panes", "-a", "-F", "#{pane_id}").split()
                return [{"id": f"sig:{pane}", "pane": pane, "title": pane, "state": "idle", "cwd": "/"} for pane in live]

            def captures(config, requests):
                self.calls.append([pane for pane, _ in requests])
                return [tmux("capture-pane", "-p", "-t", pane) for pane, _ in requests]

            def run(config, args, **kw):
                if args[:1] == ["list-panes"]:
                    self.lists.append(time.monotonic())
                return real_run(config, args, **kw)

            try:
                with patch.object(bridge, "list_agents", side_effect=list_agents), \
                     patch.object(bridge, "captures", side_effect=captures), patch.object(bridge, "run", side_effect=run), \
                     patch.object(hub, "agent_observation", return_value={}), \
                     patch.object(hub, "tell_tmux"), patch.object(hub.recovery, "observe"):
                    hub.save_connection(self.config)
                    body(hub, panes)
            finally:
                hub.stop.set()
                hub.scan_wake.get("sig") and hub.scan_wake["sig"].set()

    def agent(self, hub, pane):
        return next(a for a in hub.connections["sig"]["agents"] if a["pane"] == pane)

    def test_quiet_panes_are_not_captured_and_list_panes_once_a_tick(self):
        def body(hub, panes):
            time.sleep(1.5)
            self.calls.clear()
            self.lists.clear()
            time.sleep(2)  # (the in-place pane writes at 4 s)
            self.assertEqual(self.calls, [])
            gaps = [b - a for a, b in zip(self.lists, self.lists[1:])]
            self.assertTrue(gaps and min(gaps) >= .2, gaps)  # one list-panes a tick, ticks backing off
            self.assertGreater(max(gaps), .4)
        self.run_hub(body)

    def test_quiet_server_ten_seconds(self):
        tmux("kill-window", "-t", "t:2")

        def body(hub, panes):
            time.sleep(2.5)
            self.calls.clear()
            self.lists.clear()
            time.sleep(10)
            self.assertEqual(self.calls, [])
            self.assertLessEqual(len(self.lists), 10 / .25 / 2)
        self.run_hub(body)

    def test_printf_captures_only_that_pane_and_in_place_redraws_count(self):
        def body(hub, panes):
            time.sleep(2)
            self.calls.clear()
            tmux("send-keys", "-t", panes[0], "printf pushed-text", "Enter")
            deadline = time.monotonic() + 1.5  # one backed-off tick (5 x .25 s) and change
            while time.monotonic() < deadline and "pushed-text" not in self.agent(hub, panes[0]).get("preview", ""):
                time.sleep(.02)
            self.assertIn("pushed-text", self.agent(hub, panes[0])["preview"])
            self.assertEqual({p for call in self.calls for p in call}, {panes[0]})
            # A full-screen redraw in place: no new history, the cursor back where it was.
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline and "inplace-text" not in self.agent(hub, panes[2]).get("preview", ""):
                time.sleep(.02)
            self.assertIn("inplace-text", self.agent(hub, panes[2])["preview"])
        self.run_hub(body)

    def test_window_close_runs_a_full_scan(self):
        def body(hub, panes):
            time.sleep(2)
            self.calls.clear()
            tmux("kill-window", "-t", "t:1")
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and len(hub.connections["sig"]["agents"]) != 2:
                time.sleep(.02)
            self.assertEqual({a["pane"] for a in hub.connections["sig"]["agents"]}, {panes[0], panes[2]})
            self.assertTrue(any(set(call) == {panes[0], panes[2]} for call in self.calls), self.calls)
        self.run_hub(body)


if __name__ == "__main__":
    unittest.main()
