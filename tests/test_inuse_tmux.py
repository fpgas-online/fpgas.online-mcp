"""The shipped in-use script against a real tmux server, set up the way the Pi's login files set it up.

Since setup-pi 0.0.post126 (deploy 52), the first login on a Pi makes the shared session `default` with a
help window `h` whose pane has ended and is kept by remain-on-exit; tmux names its command `cat`
(seen on welland pi-sw2-p43, 17 Dec 2026: `cat 1 0` for current command, dead, dead status). That pane
runs nothing, so it must not read as "a program running in a tmux window".
"""

import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import pytest
from tmpdir import TEST_TMP

from fpgas_online_mcp import inuse

pytestmark = pytest.mark.skipif(shutil.which("tmux") is None, reason="needs tmux")

HELP = "This is the shared tmux session.\n"


@pytest.fixture
def tmux_env():
    TEST_TMP.mkdir(exist_ok=True)
    d = Path(tempfile.mkdtemp(dir=TEST_TMP, prefix="t"))
    (d / "help").write_text(HELP)
    env = {k: v for k, v in os.environ.items() if not k.startswith("TMUX")}
    env.update(TMUX_TMPDIR=str(d), HOME=str(d), SHELL="/bin/sh")
    yield d, env
    subprocess.run(["tmux", "kill-server"], env=env, capture_output=True, timeout=10)
    shutil.rmtree(d)


def tmux(env, *args):
    return subprocess.run(["tmux", *args], env=env, capture_output=True, text=True, timeout=10, check=True).stdout


def start_default(d, env):
    """The help window exactly as setup-pi's zprofile makes it (onpi/tmux/zprofile, 0.0.post126)."""
    tmux(env, "new-session", "-d", "-s", "default", "-n", "h", "sleep 60", ";",
         "setw", "remain-on-exit", "on", ";", "respawn-pane", "-k", f"cat {d / 'help'}")  # fmt: skip
    for _ in range(100):
        if tmux(env, "list-panes", "-t", "default:h", "-F", "#{pane_dead}").strip() == "1":
            break
        time.sleep(0.05)
    # the listing seen on the Pi
    assert tmux(env, "list-panes", "-t", "default:h", "-F", "#{pane_current_command} #{pane_dead}").split() == [
        "cat",
        "1",
    ]


def wait_for_child(env, target, args, timeout_s=10.0):
    """Wait until the pane's process has a child whose command line contains `args`: the child is what the in-use
    script reads as the window's program (`ps -A -o ppid=,args=` against `#{pane_pid}`). At most timeout_s; then fail
    naming the pane. A fixed wait could run the script before the child started (issue 35)."""
    pane = tmux(env, "list-panes", "-t", target, "-F", "#{pane_pid}").strip()
    deadline = time.monotonic() + timeout_s
    while True:
        ps = subprocess.run(["ps", "-A", "-o", "ppid=,args="], capture_output=True, text=True, timeout=10, check=True)
        kids = [f[1] for f in (line.split(None, 1) for line in ps.stdout.splitlines()) if len(f) == 2 and f[0] == pane]
        if any(args in k for k in kids):
            return
        if time.monotonic() >= deadline:
            raise AssertionError(f"no child of {target} (pid {pane}) runs {args!r} after {timeout_s:g} s: {kids}")
        time.sleep(0.05)


def windows_section(env):
    out = subprocess.run(["sh", "-c", inuse.remote_script()], env=env, capture_output=True, text=True, timeout=30)
    lines = out.stdout.splitlines()
    a = lines.index("tmux windows running a program:")
    b = next(i for i, x in enumerate(lines) if x.startswith("tmux windows running a program, idle"))
    return lines[a + 1 : b], out.stdout


def test_the_dead_help_window_is_no_program(tmux_env):
    d, env = tmux_env
    start_default(d, env)
    busy, out = windows_section(env)
    assert busy == [], out
    assert "active: a program running in a tmux window" not in out


def test_an_idle_shell_window_is_no_program_and_a_running_one_is(tmux_env):
    d, env = tmux_env
    start_default(d, env)
    # a login's window, as `new-window` in the zprofile makes it: the default shell, no command
    tmux(env, "new-window", "-d", "-t", "default", "-n", "idle")
    tmux(env, "new-window", "-d", "-t", "default", "-n", "job", "sh -c 'sleep 300; true'")
    wait_for_child(env, "default:job", "sleep 300")  # issue 35: the script reads the pane's child
    busy, out = windows_section(env)
    assert len(busy) == 1 and "sleep 300" in busy[0], out
    assert "active: a program running in a tmux window" in out


def test_the_wait_fails_when_the_program_never_starts(tmux_env):
    """The wait is bounded: a pane that never runs the program fails the test, naming the pane's children."""
    d, env = tmux_env
    start_default(d, env)
    tmux(env, "new-window", "-d", "-t", "default", "-n", "job", "sh -c 'sleep 300; true'")
    with pytest.raises(
        AssertionError,
        match=r"no child of default:job \(pid \d+\) runs 'never-started' after 0.5 s: \['sh -c sleep 300; true'\]",
    ):
        wait_for_child(env, "default:job", "never-started", timeout_s=0.5)
