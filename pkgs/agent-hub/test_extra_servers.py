import os
import tempfile
import time
import unittest
from unittest.mock import patch

from types import SimpleNamespace

import bridge
from conftest import PrivateTmux
from federation import Mesh
from server import Hub

A, B = f"hubtestA-{os.getpid()}", f"hubtestB-{os.getpid()}"


class ExtraServerTest(unittest.TestCase):
    """valerie's own tmux server (`tmux -L valerie`) is scanned as a sibling of the local connection."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        claude = os.path.join(self.dir.name, "claude")  # (pane_current_command reads "claude")
        os.symlink("/bin/sh", claude)
        self.servers = {name: PrivateTmux(name) for name in (A, B)}
        # named_socket(B) resolves under B's private dir, as `tmux -L B` would with this TMUX_TMPDIR.
        env = patch.dict(os.environ, TMUX_TMPDIR=self.servers[B].tmpdir)
        env.start()
        self.addCleanup(env.stop)
        for name, server in self.servers.items():
            server("new-session", "-d", "-s", "t", "-x", "100", "-y", "30",
                   claude, "-c", f"echo MARKER-{name[7]}; read x")

    def tearDown(self):
        for server in self.servers.values():
            server.close()
        self.dir.cleanup()

    def test_sibling_server_agents_have_distinct_ids_and_own_previews(self):
        self.assertTrue(bridge.named_socket(B))
        self.assertEqual(bridge.named_socket(f"absent-{os.getpid()}"), "")
        with tempfile.TemporaryDirectory() as directory:
            hub = Hub(directory, poll_interval=.25)
            with hub.lock:
                hub.connections.clear()
            local = {"id": "loc", "kind": "local", "label": "here", "target": "",
                     "socket": self.servers[A]("display-message", "-p", "#{socket_path}").strip()}
            try:
                with patch.object(hub, "agent_observation", return_value={}), \
                     patch.object(hub, "tell_tmux"), patch.object(hub.recovery, "observe"):
                    hub.save_connection(local)
                    hub.mesh = SimpleNamespace(is_worker=True)  # razy's live role (node.json)
                    hub.add_siblings(names=(B, f"absent-{os.getpid()}"))
                    hub.mesh = None
                    sibling, absent = f"loc~{B}", f"loc~absent-{os.getpid()}"
                    deadline = time.monotonic() + 10
                    while time.monotonic() < deadline and not (
                            hub.connections["loc"]["agents"] and hub.connections[sibling]["agents"]
                            and all(a.get("preview") for c in ("loc", sibling) for a in hub.connections[c]["agents"])):
                        time.sleep(.1)
                    [a], [b] = hub.connections["loc"]["agents"], hub.connections[sibling]["agents"]
                    self.assertEqual(a["pane"], b["pane"])  # pane ids repeat across servers
                    self.assertTrue(a["id"].startswith(f'loc:{a["pane"]}:'))  # default server: unchanged
                    self.assertTrue(b["id"].startswith(f'loc:{b["pane"]}:') and b["id"].endswith(f"~{B}"))
                    self.assertEqual((b["connection_id"], b["connection_label"], b["server"]), ("loc", "here", B))
                    self.assertNotEqual(a["id"], b["id"])
                    # One host in the snapshot, both agents under it: a controller accepts it.
                    snap = hub.snapshot(include_peers=False)
                    self.assertEqual([c["id"] for c in snap["connections"]], ["loc"])
                    self.assertEqual({x["id"] for x in snap["agents"]}, {a["id"], b["id"]})
                    Mesh.validate_worker_snapshot(None, "loc", {"connections": snap["connections"], "agents": snap["agents"]})
                    self.assertIn("MARKER-A", a["preview"])
                    self.assertIn("MARKER-B", b["preview"])
                    self.assertNotIn("MARKER-A", b["preview"])
                    config, found = hub.lookup(b["id"])  # commands go to the sibling's server
                    self.assertEqual(config["socket"], bridge.named_socket(B))
                    self.assertIn("MARKER-B", bridge.capture(config, found["pane"]))
                    # No socket: skipped silently (online, no agents, no error).
                    self.assertEqual((hub.connections[absent]["status"], hub.connections[absent]["agents"],
                                      hub.connections[absent]["error"]), ("online", [], ""))
            finally:
                hub.stop.set()
                for wake in list(hub.scan_wake.values()):
                    wake.set()


if __name__ == "__main__":
    unittest.main()
