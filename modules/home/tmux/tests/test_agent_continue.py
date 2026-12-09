# Run: python3 -I modules/home/tmux/tests/test_agent_continue.py
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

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


def write(d, name, entries):
    p = os.path.join(d, name)
    with open(p, "w") as f:
        for e in entries:
            f.write(json.dumps(e) + "\n")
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
                       CODEX_HOME=os.path.join(d, "codex"), AGENT_CONTINUE_STATE=os.path.join(d, "state"))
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
