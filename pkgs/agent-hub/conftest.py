import os
import shutil
import subprocess
import tempfile
import time

import pytest

# Tests never scan his live `tmux -L valerie` server; they pass private servers explicitly.
os.environ["AGENT_HUB_EXTRA_TMUX"] = ""


class PrivateTmux:
    """A throwaway tmux server whose socket lives in its own temp dir, never in $TMUX_TMPDIR/tmux-<uid>/.

    The dir mirrors tmux's layout (<dir>/tmux-<uid>/<name>), so with TMUX_TMPDIR=<dir>
    bridge.named_socket(name) finds it. close() kills its sessions (the server exits with
    the last one; kill-server is off-limits) and removes the socket and dir.
    """

    def __init__(self, name="hubtest"):
        self.name = name
        self.dir = tempfile.mkdtemp(prefix="hubtmux-", dir="/tmp")  # short: socket paths cap at ~107 bytes
        self.tmpdir = self.dir
        base = os.path.join(self.dir, f"tmux-{os.getuid()}")
        os.mkdir(base, 0o700)
        self.socket = os.path.join(base, name)

    def run(self, *args):
        return subprocess.run(["tmux", "-S", self.socket, "-f", "/dev/null", *args],
                              capture_output=True, text=True, check=False)

    def __call__(self, *args):
        r = self.run(*args)
        assert r.returncode == 0, r.stderr
        return r.stdout

    def close(self):
        for session in self.run("list-sessions", "-F", "#{session_id}").stdout.split():
            self.run("kill-session", "-t", session)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and self.run("list-sessions").returncode == 0:
            time.sleep(.05)
        shutil.rmtree(self.dir, ignore_errors=True)


@pytest.fixture
def private_tmux():
    servers = []

    def make(name="hubtest"):
        servers.append(PrivateTmux(name))
        return servers[-1]

    yield make
    for server in servers:
        server.close()
