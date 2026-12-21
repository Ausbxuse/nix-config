"""Keep live agents at the front of main in tmux order, which Valerie reads and edits."""

import subprocess
import sys
import time
from collections import defaultdict, namedtuple
from pathlib import Path

FIELDS = ("session_name window_id window_index window_name window_active pane_id "
          "pane_pid pane_current_command pane_current_path pane_active pane_dead "
          "@task-root @agent-pane @pane-role @workbench-window @term-window").split()
FORMAT = "\x1f".join("#{" + field + "}" for field in FIELDS)
Pane = namedtuple("Pane", "session window index name shown id pid command cwd active dead "
                          "root agent role owner terminal")


def tmux(*args):
    return subprocess.check_output(["tmux", *args], text=True).rstrip("\n")


def snapshot():
    rows = tmux("list-panes", "-a", "-F", FORMAT).split("\n")
    windows = defaultdict(list)
    for row in rows:
        p = Pane(*row.split("\x1f"))
        # Grouped terminal sessions repeat the same pane IDs.
        if p.session in ("main", "main-terms", "main-aux"):
            windows[p.window].append(p)
    return windows


def is_agent(p):
    if p.dead == "1":
        return False
    # A wrapper can share its foreground process group with Codex.
    ids = [p.pid]
    if p.command in ("zsh", "bash", "sh", "fish", "codex", "claude"):
        try:
            ids += Path(f"/proc/{p.pid}/task/{p.pid}/children").read_text().split()
        except OSError:
            pass
    for pid in ids:
        try:
            proc = Path("/proc") / pid
            command = (proc / "comm").read_text().strip()
            if command == "codex":
                args = (proc / "cmdline").read_bytes().split(b"\0")[1:]
                if args[:1] != [b"exec"] and b"app-server" not in args:
                    return True
            if command == "claude" or command.startswith(".claude-unwrapp"):
                return True
        except OSError:
            continue
    return p.command == "claude"


def separate(windows, agents):
    names = {group[0].name for group in windows.values() if group[0].session == "main"}
    for group in windows.values():
        live = [p for p in group if p.id in agents]
        if not live:
            continue
        first = group[0]
        if first.session == "main":
            if len(group) == 1:
                continue
            keep = max(live, key=lambda p: (p.id == p.agent, p.active))
            extra = next(p for p in group if p != keep)
            if extra.id not in agents:
                if not any(g[0].session == "main-aux" for g in windows.values()):
                    tmux("new-session", "-d", "-s", "main-aux", "-n", "shell")
                tmux("set", "-pu", "-t", extra.id, "@pane-role", ";",
                     "set", "-pu", "-t", extra.id, "@workbench-window", ";",
                     "break-pane", "-d", "-s", extra.id, "-t", "=main-aux:",
                     "-n", f"{extra.name}-{extra.command}")
                return True
        else:
            extra = live[0]
        name = extra.name
        suffix = 2
        while name in names:
            name = f"{extra.name}-{suffix}"
            suffix += 1
        if len(group) > 1:
            tmux("break-pane", "-d", "-s", extra.id, "-t", "=main:", "-n", name)
        else:
            # Keep the paired terminal window and all links to it alive.
            shell = tmux("new-window", "-dP", "-F", "#{pane_id}", "-t", "=main:",
                         "-n", name, "-c", extra.cwd)
            tmux("swap-pane", "-d", "-s", extra.id, "-t", shell)
            if extra.role == "terminal":
                tmux("set", "-p", "-t", shell, "@pane-role", "terminal", ";",
                     "set", "-p", "-t", shell, "@workbench-window", extra.owner)
        return True  # Re-read IDs and positions after each structural change.
    return False


def reconcile():
    while True:
        windows = snapshot()
        main = [group[0] for group in windows.values() if group[0].session == "main"]
        if not main:
            return
        agents = {p.id for group in windows.values() for p in group if is_agent(p)}
        if not agents:
            return
        if not separate(windows, agents):
            break

    live = [p for p in main if p.id in agents]
    commands = []
    for p in live:
        if p.root and p.agent == p.id and p.role == "agent" and p.owner == p.window:
            continue
        for key, value in (("@task-root", p.root or p.cwd), ("@task-name", p.name),
                           ("@agent-pane", p.id), ("@focus-pane", p.id), ("@primary", "agent")):
            commands += ["set", "-w", "-t", p.window, key, value, ";"]
        commands += ["set", "-p", "-t", p.id, "@pane-role", "agent", ";",
                     "set", "-p", "-t", p.id, "@workbench-window", p.window, ";"]

    # Keep the live agents in their current relative order after either UI swaps them.
    order = main.copy()
    if any(int(p.index) != i for i, p in enumerate(main, 1)):
        commands += ["move-window", "-r", "-t", "=main:", ";"]
    for i, p in enumerate(live):
        j = order.index(p)
        if i != j:
            commands += ["swap-window", "-d", "-s", p.window, "-t", order[i].window, ";"]
            order[i], order[j] = order[j], order[i]
    if order != main:
        shown = next(p for p in main if p.shown == "1")
        commands += ["select-window", "-t", shown.window, ";"]
    if commands:
        tmux(*commands[:-1])
    paired = [windows.get(p.terminal) for p in live]
    return any(not group or int(group[0].index) != i for i, group in enumerate(paired, 1))


if __name__ == "__main__":
    if "--watch" in sys.argv:
        # Let tmux-resurrect reconstruct the previous window layout before moving panes.
        time.sleep(5)
    while True:
        try:
            if reconcile() and "--watch" in sys.argv:
                helper = Path.home() / ".local/bin/tmux/workbench.sh"
                subprocess.run([helper, "sync-paired-terminals", "main"], check=True)
        except subprocess.CalledProcessError:
            if "--watch" not in sys.argv:
                raise
        if "--watch" not in sys.argv:
            break
        time.sleep(2)
