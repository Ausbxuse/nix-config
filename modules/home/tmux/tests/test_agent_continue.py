# Run: python3 -I modules/home/tmux/tests/test_agent_continue.py
import importlib.util
import http.server
import json
import os
import subprocess
import sys
import socket
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "agent-continue.py")
spec = importlib.util.spec_from_file_location("agent_continue", SCRIPT)
ac = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ac)

SID = "11111111-2222-3333-4444-555555555555"


def user(text, **kw):
    return {"type": "user", "uuid": "u-" + text[:8], "message": {"role": "user", "content": text}, **kw}


def asst(*blocks, stop=None):
    return {"type": "assistant", "uuid": "a-%d" % len(blocks), "message": {"content": list(blocks), "stop_reason": stop}}


TEXT = {"type": "text", "text": "Done."}
TOOL_USE = {"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}
TOOL_RESULT = {"type": "user", "uuid": "r1", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1"}]}}

CASES = {
    "finished": ([user("fix it"), asst(TEXT, stop="end_turn"),
                  {"type": "system", "subtype": "turn_duration"}], "finished"),
    "pending tool_use": ([user("fix it"), asst(TOOL_USE, stop="tool_use")], "interrupted"),
    "tool_result unanswered": ([user("fix it"), asst(TOOL_USE), TOOL_RESULT], "interrupted"),
    "unanswered prompt": ([user("fix it"), asst(TEXT, stop="end_turn"), user("now the tests")], "interrupted"),
    "user interrupt": ([user("fix it"), asst(TOOL_USE), user("[Request interrupted by user for tool use]")],
                       "user-interrupted"),
    "sidechain ignored": ([user("fix it"), asst(TEXT, stop="end_turn"),
                           user("subagent prompt", isSidechain=True)], "finished"),
}


def iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat().replace("+00:00", "Z")


def write(d, name, entries, at=None):
    """Write a transcript; every entry is stamped `at` (epoch, default now) unless it has a timestamp."""
    p = os.path.join(d, name)
    stamp = iso(time.time() if at is None else at)
    with open(p, "w") as f:
        for e in entries:
            f.write(json.dumps({"timestamp": stamp, **e}) + "\n")
    return p


class Decide(unittest.TestCase):
    def test_claude(self):
        with tempfile.TemporaryDirectory() as d:
            for name, (entries, want) in CASES.items():
                with self.subTest(name):
                    self.assertEqual(ac.claude_state(write(d, "t.jsonl", entries))[0], want)

    def test_codex(self):
        ev = lambda t, **p: {"type": "event_msg", "payload": {"type": t, **p}}  # noqa: E731
        with tempfile.TemporaryDirectory() as d:
            for entries, want in [
                ([ev("task_started", turn_id="1"), ev("task_complete")], "finished"),
                ([ev("task_started", turn_id="1"), ev("task_complete"), ev("task_started", turn_id="2")], "interrupted"),
                ([ev("task_started", turn_id="1"), ev("turn_aborted", reason="interrupted")], "user-interrupted"),
            ]:
                self.assertEqual(ac.codex_state(write(d, "r.jsonl", entries))[0], want)


FAKE_AGENT = r"""#!/usr/bin/env bash
# Stand-in for claude: draws its input box after a delay, logs what is typed.
sleep 2
printf '────\n❯ \n────\n'
while IFS= read -r line; do printf '%s\n' "$line" >> "$AC_LOG"; done
"""


def private_tmux(d):
    """tmux argv for a throwaway server whose socket is <d>/sock (never in the user's tmux dir),
    and a stop() that kills its sessions (the server exits with the last) and removes the socket."""
    sock = os.path.join(d, "sock")
    tmux = ["tmux", "-S", sock, "-f", "/dev/null"]

    def stop():
        listed = subprocess.run(tmux + ["list-sessions", "-F", "#{session_id}"], capture_output=True, text=True)
        for session in listed.stdout.split():
            subprocess.run(tmux + ["kill-session", "-t", session], capture_output=True)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and subprocess.run(tmux + ["list-sessions"], capture_output=True).returncode == 0:
            time.sleep(.05)
        if os.path.exists(sock):
            os.unlink(sock)

    return tmux, stop


class FakeHub:
    """A local /api/state that reports `states` ({pane id: state}) for this host."""

    def __init__(self):
        self.states = {}
        hub = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = json.dumps({"agents": [{"connection_id": socket.gethostname(), "pane": p, "state": st}
                                              for p, st in hub.states.items()]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def dead_url():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return "http://127.0.0.1:%d" % s.getsockname()[1]


SPINNER_AGENT = FAKE_AGENT.replace("printf '────", "printf '✶ Pondering… (12s · ↓ 1.2k tokens)\\n\\n────")


class Busy(unittest.TestCase):
    """An interrupted transcript in one pane; only the busy rule decides."""

    def run_one(self, agent_src, hub_url, hub=None, hub_state=None, at=None, shutdown=None):
        with tempfile.TemporaryDirectory(dir="/tmp") as d:
            tmux, stop_tmux = private_tmux(d)
            fake = os.path.join(d, "bin", "claude")
            os.makedirs(os.path.dirname(fake))
            with open(fake, "w") as f:
                f.write(agent_src)
            os.chmod(fake, 0o755)
            proj = os.path.join(d, "claude", "projects", "p")
            os.makedirs(proj)
            write(proj, SID + ".jsonl", CASES["pending tool_use"][0], at)
            env = dict(os.environ, AGENT_CONTINUE_TMUX=" ".join(tmux), CLAUDE_CONFIG_DIR=os.path.join(d, "claude"),
                       CODEX_HOME=os.path.join(d, "codex"), AGENT_CONTINUE_STATE=os.path.join(d, "state"),
                       AGENT_CONTINUE_HUB=hub_url,
                       AGENT_CONTINUE_SHUTDOWN=str(time.time() if shutdown is None else shutdown))
            log = os.path.join(d, "a.log")
            open(log, "w").close()
            try:
                subprocess.run(tmux + ["new-session", "-d", "-s", "a", "-x", "80", "-y", "20", "-e",
                                       f"AC_LOG={log}", f"{fake} --resume {SID}"], check=True)
                pane = subprocess.run(tmux + ["list-panes", "-t", "a", "-F", "#{pane_id}"],
                                      capture_output=True, text=True).stdout.strip()
                if hub is not None:
                    hub.states = {pane: hub_state}
                out = subprocess.run([sys.executable, "-I", SCRIPT, "--timeout", "5"], env=env,
                                     capture_output=True, text=True, timeout=30).stdout
                time.sleep(0.3)
                got = open(log).read()
            finally:
                stop_tmux()
            return got, out

    def test_hub_says_working_no_send(self):
        hub = FakeHub()
        try:
            got, out = self.run_one(FAKE_AGENT, hub.url, hub, "running")
        finally:
            hub.close()
        self.assertEqual(got, "", out)
        self.assertNotIn("sent continue", out)

    def test_hub_says_idle_sends_once(self):
        hub = FakeHub()
        try:
            got, out = self.run_one(FAKE_AGENT, hub.url, hub, "idle")
        finally:
            hub.close()
        self.assertEqual(got, "continue\n", out)
        self.assertEqual(out.count("sent continue"), 1, out)

    def test_hub_down_spinner_no_send(self):
        got, out = self.run_one(SPINNER_AGENT, dead_url())
        self.assertEqual(got, "", out)
        self.assertNotIn("sent continue", out)


class Age(unittest.TestCase):
    """Only interruptions by the previous shutdown are continued."""

    def test_unit(self):
        shut, now = 1_000_000.0, 1_100_000.0
        self.assertIsNone(ac.too_old(shut - 60, shut, now))
        self.assertEqual(ac.too_old(shut - 3 * 86400, shut, now), "interrupted 3 d before the shutdown")
        self.assertIsNone(ac.too_old(now - 3600, None, now))
        self.assertIn("ago", ac.too_old(now - 13 * 3600, None, now))
        self.assertIsNotNone(ac.too_old(None, shut, now))

    def test_right_before_shutdown_sends(self):
        shut = time.time() - 3600
        got, out = Busy().run_one(FAKE_AGENT, dead_url(), at=shut - 120, shutdown=shut)
        self.assertEqual(got, "continue\n", out)

    def test_three_days_older_skips(self):
        shut = time.time() - 3600
        got, out = Busy().run_one(FAKE_AGENT, dead_url(), at=shut - 3 * 86400, shutdown=shut)
        self.assertEqual(got, "", out)
        self.assertIn("interrupted 3 d before the shutdown: skip", out)


class LiveTmux(unittest.TestCase):
    def test_sends_once_to_the_interrupted_pane(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as d:
            tmux, stop_tmux = private_tmux(d)
            bindir = os.path.join(d, "bin")
            os.makedirs(bindir)
            fake = os.path.join(bindir, "claude")
            with open(fake, "w") as f:
                f.write(FAKE_AGENT)
            os.chmod(fake, 0o755)
            proj = os.path.join(d, "claude", "projects", "p")
            os.makedirs(proj)
            done_sid = SID.replace("1", "9")
            write(proj, SID + ".jsonl", CASES["pending tool_use"][0])
            write(proj, done_sid + ".jsonl", CASES["finished"][0])
            env = dict(os.environ, AGENT_CONTINUE_TMUX=" ".join(tmux), CLAUDE_CONFIG_DIR=os.path.join(d, "claude"),
                       CODEX_HOME=os.path.join(d, "codex"), AGENT_CONTINUE_STATE=os.path.join(d, "state"),
                       AGENT_CONTINUE_HUB=dead_url(), AGENT_CONTINUE_SHUTDOWN=str(time.time()))
            logs = {}
            try:
                for name, sid in (("int", SID), ("fin", done_sid)):
                    logs[name] = os.path.join(d, name + ".log")
                    open(logs[name], "w").close()
                    subprocess.run(tmux + ["new-session", "-d", "-s", name, "-x", "80", "-y", "20", "-e",
                                           f"AC_LOG={logs[name]}", f"{fake} --resume {sid}"], check=True)
                run = lambda: subprocess.run([sys.executable, "-I", SCRIPT, "--timeout", "8"], env=env,  # noqa: E731
                                             capture_output=True, text=True, timeout=30).stdout
                out1 = run()
                time.sleep(0.5)
                out2 = run()
                got = {k: open(v).read() for k, v in logs.items()}
            finally:
                stop_tmux()
            self.assertEqual(got["int"], "continue\n", out1)
            self.assertEqual(got["fin"], "", out1)
            self.assertIn("sent continue", out1)
            self.assertIn("already continued", out2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
