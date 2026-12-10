import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import bridge
from conftest import PrivateTmux
from server import Hub


class LaunchListedTest(unittest.TestCase):
    """spawnwin ("the new spawned agent does not directly spawn a tmux window"): a launch returns
    once its tmux window exists and the hub lists its agent, so valerie opens and focuses its
    window off the reply, not a scan later (here a scan every 30 s)."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        bin_dir = Path(self.dir.name) / "bin"
        bin_dir.mkdir()
        (bin_dir / "claude").write_text("#!/bin/sh\nexec sleep 60\n")
        (bin_dir / "claude").chmod(0o755)
        env = patch.dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}")
        env.start()
        self.addCleanup(env.stop)
        self.tmux = PrivateTmux(f"hubtest-launch-{os.getpid()}")
        self.tmux("new-session", "-d", "-s", "main", "-n", "shell", "sh")

    def tearDown(self):
        self.tmux.close()
        self.dir.cleanup()

    def test_a_launch_returns_its_window_and_its_listed_agent(self):
        with tempfile.TemporaryDirectory() as directory:
            hub = Hub(directory, poll_interval=30)
            with hub.lock:
                hub.connections.clear()
            local = {"id": "loc", "kind": "local", "label": "here", "target": "", "socket": self.tmux.socket}
            try:
                with patch.object(hub, "agent_observation", return_value={}), \
                     patch.object(hub, "tell_tmux"), patch.object(hub.recovery, "observe"):
                    hub.save_connection(local)
                    deadline = time.monotonic() + 10
                    while time.monotonic() < deadline and not hub.scanned.get("loc"):
                        time.sleep(.05)
                    self.assertTrue(hub.scanned.get("loc"))  # the first scan; the next is 30 s away
                    reply = hub.local_action({"type": "launch", "connection_id": "loc", "cwd": self.dir.name,
                                              "message": "fix the spring", "runtime": "claude"})
                    launched = reply["launched"]
                    # the tmux window is there when the call returns
                    windows = self.tmux("list-windows", "-t", "=main", "-F", "#{pane_id} #{window_id}").split("\n")
                    window = next((w.split()[1] for w in windows if w.split()[:1] == [launched["pane"]]), "")
                    self.assertTrue(window.startswith("@"))
                    self.assertEqual(launched["window"], window)
                    # and the hub lists its agent already: in the reply and in its snapshot
                    agent = launched.get("agent") or {}
                    self.assertTrue(agent.get("id", "").startswith(f"loc:{launched['pane']}:"), agent)
                    self.assertIn(f":{window}:", agent["id"])
                    self.assertEqual(agent["connection_label"], "here")
                    listed = [a["id"] for a in hub.snapshot(include_peers=False, include_notifications=False)["agents"]]
                    self.assertIn(agent["id"], listed)
            finally:
                hub.stop.set()
                for wake in list(hub.scan_wake.values()):
                    wake.set()


if __name__ == "__main__":
    unittest.main()
