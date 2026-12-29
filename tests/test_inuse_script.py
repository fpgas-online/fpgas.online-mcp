"""The in-use script itself, run locally under plain `sh` with fake `tmux`, `ps`, `who`, `ss` and `date`.

Each awk on the host may be mawk (Raspberry Pi OS's default), gawk or busybox, so every case runs with
each one installed here. No ssh: the script reads only what the fakes print.
"""

import os
import re
import shutil
import subprocess
import tempfile
import time
from importlib import resources
from pathlib import Path

import pytest
from tmpdir import TEST_TMP

from fpgas_online_mcp import inuse

AWKS = [a for a in ("mawk", "gawk", "busybox") if shutil.which(a)]

# the fake `ps` walks /proc/<pid>/stat to print the script's own process chain
pytestmark = pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="needs Linux /proc for the fake ps")

# `ps -A -o pid=,ppid=,etimes=,args=`: the script finds its own login by walking up from `$$` to an
# `sshd-session: pi@...` line, so the fake prints the real chain of the script's processes up to the
# test process, which it calls the sshd of this login, then the extra lines of the case.
FAKE_PS = r"""#!/bin/sh
[ "$1" = -A ] || { echo "fake ps: $*" >&2; exit 2; }
if [ "$3" = ppid=,args= ]; then cat "$FAKE/ps_a"; [ ! -f "$FAKE/ps_a.fails" ]; exit; fi
p=$$
while [ -n "$p" ] && [ "$p" != 0 ]; do
  pp=$(awk '{ sub(/.*\) /, ""); print $2 }' "/proc/$p/stat")
  if [ "$p" = "$FAKE_SSHD" ]; then echo "$p 1 100 sshd-session: pi@notty"; break; fi
  echo "$p $pp 1 sh"
  p=$pp
done
cat "$FAKE/ps_u"
[ ! -f "$FAKE/ps_u.fails" ]
"""

FAKE_TMUX = r"""#!/bin/sh
case "$1 $3 $4" in
  "list-clients #{client_pid}"*) f=self_clients ;;
  list-clients*) f=clients ;;
  list-sessions*) f=sessions ;;
  "list-panes -F #{pane_tty}"*) f=pane_ttys ;;
  "list-panes -F #{pane_id}"*) f=self_panes ;;
  list-panes*) f=panes ;;
  *) echo "fake tmux: $*" >&2; exit 2 ;;
esac
if [ -f "$FAKE/$f.err" ]; then cat "$FAKE/$f.err" >&2; exit 1; fi
echo "$*" >> "$FAKE/tmux_args"
cat "$FAKE/$f"
"""


@pytest.fixture
def scratch():
    TEST_TMP.mkdir(parents=True, exist_ok=True)
    d = Path(tempfile.mkdtemp(prefix="inuse-sh-", dir=TEST_TMP))
    yield d
    shutil.rmtree(d)


def run_script(
    scratch: Path,
    awk: str,
    *,
    clients: str | None = "",
    panes: str = "",
    pane_ttys: str = "",
    self_panes: str = "",
    sessions: str = "",
    self_clients: str = "",
    self_token: str | None = None,
    self_raw: str | None = None,
    ps_a: str = "",
    ps_u: str = "",
    who: str = "",
    uploads_age_s: int | None = None,
    now: int | None = None,
    errors: dict[str, str] | None = None,
    fails: tuple[str, ...] = (),
    tty_age_s: int = 4000,
    awk_fails_at: int = 0,
    uploads_link: bool = False,
    uploads_extra: tuple[int, ...] = (),
) -> str:
    """Run the shipped script with fake tools. Times in the fake outputs are `{agoN}` templates.

    `pane_ttys`: what `tmux list-panes -F '#{pane_tty} #{pane_current_command} #{pane_start_command}'` prints.
    `self_panes`, `sessions`, `self_clients`: what tmux prints for the caller's own terminal (issue 52).
    `self_token`: given to remote_script; `self_raw`: put between the script's quotes as it is, unchecked.
    `errors`: what tmux says when `clients`, `panes` or `pane_ttys` fails. `fails`: tools (who, ss, ps_a, find,
    stat, sort, tail) that exit 1. `tty_age_s`: the age of the last key press that stat reads from pts/0.
    `uploads_extra`: the ages of more files in ~/Uploads (after design.bit and the folder, at `uploads_age_s`)."""
    now = int(time.time()) if now is None else now
    fake, bin_, home = scratch / "fake", scratch / "bin", scratch / "home"
    for d in (fake, bin_, home):
        d.mkdir(parents=True)

    def fill(s: str) -> str:
        return re.sub(r"\{ago(\d+)\}", lambda m: str(now - int(m[1])), s)

    files = {"panes": panes, "pane_ttys": pane_ttys, "self_panes": self_panes, "sessions": sessions,
             "self_clients": self_clients, "ps_a": ps_a, "ps_u": ps_u, "who": who, "ss": ""}  # fmt: skip
    if clients is None:
        (fake / "clients.err").write_text("no server running on /tmp/tmux-1000/default\n")
        (fake / "panes.err").write_text("no server running on /tmp/tmux-1000/default\n")
        (fake / "pane_ttys.err").write_text("no server running on /tmp/tmux-1000/default\n")
    else:
        files["clients"] = clients
    for name, text in files.items():
        (fake / name).write_text(fill(text))
    for name, text in (errors or {}).items():
        (fake / f"{name}.err").write_text(text)
    for name in fails:
        (fake / f"{name}.fails").touch()
    tools = {
        "tmux": FAKE_TMUX,
        "ps": FAKE_PS,
        "who": '#!/bin/sh\ncat "$FAKE/who"; [ ! -f "$FAKE/who.fails" ]\n',
        "ss": '#!/bin/sh\ncat "$FAKE/ss"; [ ! -f "$FAKE/ss.fails" ]\n',
        "find": f'#!/bin/sh\n{shutil.which("find")} "$@"; r=$?; [ ! -f "$FAKE/find.fails" ] && exit $r\n',
        "stat": f'#!/bin/sh\n[ "$3" = /dev/pts/0 ] && [ ! -f "$FAKE/stat.fails" ] && echo {now - tty_age_s}\n',
        "date": f"#!/bin/sh\necho {now}\n",
    }
    for name in {"sort", "tail"} & set(fails):
        tools[name] = "#!/bin/sh\ncat > /dev/null\nexit 126\n"
    # the fake ps uses the real awk, so only the script's own calls are counted. Each call takes the next number by
    # making a directory: calls in one pipeline can start together
    real_awk = "busybox awk" if awk == "busybox" else shutil.which(awk)
    tools["awk"] = f"""#!/bin/sh
n=1
until mkdir "$FAKE/awk.$n" 2> "$FAKE/mkdir.$$"; do n=$((n+1)); [ "$n" -lt 200 ] || exit 2; done
echo "$n" >> "$FAKE/awk_calls"
[ "$n" != {awk_fails_at} ] || {{ cat > /dev/null; exit 126; }}
exec {real_awk} "$@"
"""
    tools["ps"] = FAKE_PS.replace("$(awk ", f"$({real_awk} ")
    for name, text in tools.items():
        (bin_ / name).write_text(text)
        (bin_ / name).chmod(0o755)
    if uploads_age_s is not None:
        up = home / "Uploads"
        if uploads_link:
            up.symlink_to(scratch / "elsewhere")
        (scratch / "elsewhere" if uploads_link else up).mkdir()
        (up / "design.bit").write_text("x")
        for i, age in enumerate(uploads_extra):
            (up / f"f{i}").write_text("y")
            os.utime(up / f"f{i}", (now - age, now - age))
        for p in (up / "design.bit", up):
            os.utime(p, (now - uploads_age_s, now - uploads_age_s))
    env = {
        "PATH": f"{bin_}:{os.environ['PATH']}",
        "HOME": str(home),
        "FAKE": str(fake),
        "FAKE_SSHD": str(os.getpid()),
        "SSH_CONNECTION": "1.2.3.4 5555 5.6.7.8 22",
        "LC_ALL": "C",
    }
    script = inuse.remote_script(self_token=self_token)
    if self_raw is not None:
        script = script.replace("\nself=''\n", f"\nself='{self_raw}'\n")
    r = subprocess.run(["sh", "-c", script], env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return r.stdout


def verdict_of(out: str) -> str:
    return out.rstrip("\n").splitlines()[-1]


@pytest.fixture(params=AWKS)
def awk(request):
    return request.param


def test_nothing_running_is_idle(scratch, awk):
    out = run_script(scratch, awk, clients=None)
    assert verdict_of(out) == "verdict: idle", out
    assert inuse.parse_script_output(out) == ("idle", [])


# --- a check that fails is never "idle" --------------------------------------------------------------

DENIED = "error connecting to /tmp/tmux-1000/default (Permission denied)\n"


@pytest.mark.parametrize(
    ("case", "says"),
    [
        ({"errors": {"clients": DENIED}}, "tmux: unexpected: error connecting"),
        ({"errors": {"panes": DENIED}}, "could not check: tmux windows (error connecting"),
        ({"errors": {"panes": "server exited unexpectedly\n"}}, "could not check: tmux windows (server exited"),
        ({"fails": ("who",)}, "could not check: ssh terminals (who failed)"),
        ({"fails": ("ps_a",)}, "could not check: running programs (ps failed)"),
        ({"fails": ("ps_u",)}, "could not check: commands of other logins (ps failed)"),
        ({"fails": ("ss",)}, "could not check: ssh connections (ss failed)"),
        ({"fails": ("find",), "uploads_age_s": 4000}, "could not check: ~/Uploads (find failed)"),
        ({"fails": ("sort",), "uploads_age_s": 10}, "could not check: ~/Uploads (no time read)"),
        ({"fails": ("tail",), "uploads_age_s": 10}, "could not check: ~/Uploads (no time read)"),
        ({"ps_a": "9 sshd-session: pi@pts/0\n", "fails": ("stat",)}, "pts/0 (not-in-who) idle >= ? s"),
        ({"who": "pi pts/0 2026-12-12 09:00   ?   77 (1.2.3.4)\n"}, "pts/0 (1.2.3.4) idle >= ? s"),
    ],
)  # fmt: skip
def test_a_failed_check_is_unknown_and_named(scratch, awk, case, says):
    out = run_script(scratch, awk, **case)
    assert verdict_of(out) == "verdict: unknown (treat as in use)", out
    verdict, signals = inuse.parse_script_output(out)
    assert verdict == "unknown" and any(says in s for s in signals), signals


@pytest.mark.parametrize(("age", "want"), [(10, "in use"), (4000, "idle")])
@pytest.mark.parametrize("who", ["", "pi pts/3 2026-12-12 09:00 01:00 77 (1.2.3.4)\n"])
def test_a_terminal_that_who_does_not_list_has_the_time_of_its_last_key_press(scratch, awk, who, age, want):
    out = run_script(
        scratch, awk, ps_a="9 sshd: pi@pts/0,pts/3\n" if who else "9 sshd: pi@pts/0\n", who=who, tty_age_s=age
    )
    assert verdict_of(out) == f"verdict: {want}" and f"  pts/0 (not-in-who) idle >= {age} s" in out, out


BUSY = {
    "clients": "{ago10} /dev/pts/1 default-0\n",
    "panes": "50 {ago10} openFPGALoader\n",
    "ps_a": "9 sshd: pi@pts/0\n",  # not in who; run with a key press 10 s ago
    "who": "pi pts/3 2026-12-12 09:00 . 77 (1.2.3.4)\n",
    "ps_u": "70 1 50 sshd: pi@notty\n71 70 9 openFPGALoader x.bit\n",
}


@pytest.mark.parametrize("signal", BUSY)
def test_no_single_awk_failure_hides_a_busy_board(scratch, signal):
    """The n-th awk of the script fails, for every n: a board with one sign of use is never idle."""
    case, awk = {signal: BUSY[signal], "tty_age_s": 10}, AWKS[0]
    assert verdict_of(run_script(scratch / "0", awk, **case)) == "verdict: in use"
    ran = len((scratch / "0/fake/awk_calls").read_text().splitlines())
    assert ran > 8
    for n in range(1, ran + 1):
        out = run_script(scratch / str(n), awk, awk_fails_at=n, **case)
        assert verdict_of(out) != "verdict: idle", (n, out)
        assert inuse.parse_script_output(out)[0] != "idle", (n, out)


def test_a_symlinked_uploads_is_followed(scratch, awk):
    out = run_script(scratch, awk, uploads_age_s=1000, uploads_link=True)
    assert "newest change in ~/Uploads: 1000 s ago" in out and verdict_of(out) == "verdict: idle", out


def test_a_tmux_client_without_a_key_press_time_is_in_use(scratch, awk):
    out = run_script(scratch, awk, clients=" /dev/pts/1 default-0\n")
    assert verdict_of(out) == "verdict: in use", out


def test_a_sudo_command_of_another_login_is_in_use(scratch, awk):
    """It runs as root. The fake ps refuses anything but `ps -A`: `ps -u` would not list it (seen on real Pis)."""
    out = run_script(scratch, awk, ps_u="70 1 50 sshd: pi@notty\n71 70 9 sudo openFPGALoader x.bit\n")
    assert verdict_of(out) == "verdict: in use" and "sudo openFPGALoader x.bit" in out, out


def test_no_tmux_socket_is_no_clients(scratch, awk):
    none = "error connecting to /tmp/tmux-1000/default (No such file or directory)\n"
    out = run_script(scratch, awk, errors={"clients": none, "panes": none})
    assert verdict_of(out) == "verdict: idle", out


def test_an_idle_terminal_that_who_lists_is_idle(scratch, awk):
    out = run_script(scratch, awk, who="pi pts/0 2026-12-12 09:00 01:00 77 (1.2.3.4)\n",
                     ps_a="9 sshd-session: pi@pts/0\n9 sshd-session: pi@notty\n")  # fmt: skip
    assert verdict_of(out) == "verdict: idle", out


# --- tmux clients: 5 minutes ----------------------------------------------------------------------


def test_tmux_client_key_press_under_300s_is_active(scratch, awk):
    out = run_script(scratch, awk, clients="{ago299} /dev/pts/0 default-0\n")
    assert "active: tmux client, 299 s ago" in out and verdict_of(out) == "verdict: in use", out


def test_tmux_client_key_press_over_300s_is_not_active(scratch, awk):
    out = run_script(scratch, awk, clients="{ago301} /dev/pts/0 default-0\n")
    assert "active: tmux client" not in out and verdict_of(out) == "verdict: idle", out
    assert "  /dev/pts/0 default-0 idle 301 s" in out


# --- programs in tmux windows: in use only with a key press in their session under 5 minutes -------

PANES_MINICOM = "100 {ago%d} minicom\n200 {ago%d} zsh\n"


def test_tmux_window_asks_tmux_for_the_session_key_press_clock(scratch, awk):
    run_script(scratch, awk, clients="", panes=PANES_MINICOM % (10, 10))
    args = (scratch / "fake" / "tmux_args").read_text()
    assert "list-panes -a -F #{?pane_dead,,#{pane_pid} #{session_activity} #{pane_current_command}}" in args


def test_program_with_a_key_press_under_300s_is_in_use(scratch, awk):
    out = run_script(scratch, awk, panes=PANES_MINICOM % (200, 200))
    assert "  window pid 100 (minicom): minicom" in out and "), no key press" not in out, out
    assert "active: a program running in a tmux window" in out and verdict_of(out) == "verdict: in use", out


def test_program_without_a_key_press_for_over_300s_is_idle_and_named(scratch, awk):
    out = run_script(scratch, awk, panes=PANES_MINICOM % (1100, 1100))
    assert "active: a program running in a tmux window" not in out and verdict_of(out) == "verdict: idle", out
    assert "  window pid 100 (minicom), no key press for 18 min: minicom" in out, out
    verdict, signals = inuse.parse_script_output(out)
    assert verdict == "idle"
    assert signals == ["board says: tmux window pid 100 (minicom): no key press for 18 min: minicom"]


def test_shell_with_a_child_and_no_key_press_is_idle_and_names_the_child(scratch, awk):
    out = run_script(scratch, awk, panes="300 {ago400} bash\n", ps_a="  300 sleep 120\n  999 other\n")
    assert verdict_of(out) == "verdict: idle", out
    assert "  window pid 300 (bash), no key press for 6 min: sleep 120" in out, out


def test_a_dead_pane_is_not_listed(scratch, awk):
    # tmux gives an empty line for a pane that has ended (the help window since setup-pi 0.0.post126)
    out = run_script(scratch, awk, panes="\n300 {ago10} zsh\n\n")
    assert "window pid" not in out and verdict_of(out) == "verdict: idle", out


def test_shell_at_its_prompt_is_not_listed(scratch, awk):
    out = run_script(scratch, awk, panes="300 {ago10} bash\n301 {ago10} tail\n")
    assert "window pid" not in out and verdict_of(out) == "verdict: idle", out


def test_program_whose_session_time_tmux_cannot_tell_is_in_use(scratch, awk):
    out = run_script(scratch, awk, panes="100  minicom\n101 x htop\n")
    assert "  window pid 100 (minicom): minicom" in out and "  window pid 101 (htop): htop" in out, out
    assert "), no key press" not in out and verdict_of(out) == "verdict: in use", out


def test_window_in_two_sessions_counts_the_newest_key_press(scratch, awk):
    """A window linked into two sessions (a session group) is listed once per session."""
    out = run_script(scratch, awk, panes="100 {ago5000} minicom\n100 {ago20} minicom\n100 {ago4000} minicom\n")
    assert verdict_of(out) == "verdict: in use" and "), no key press" not in out, out


# The idle rule is `now - session_activity >= 300`, matching the client rule (active under 300 s).
@pytest.mark.parametrize(("age", "idle"), [(299, False), (300, True)])
def test_window_300s_edge(scratch, awk, age, idle):
    out = run_script(scratch, awk, panes=f"100 {{ago{age}}} minicom\n")
    assert ("), no key press for 5 min: minicom" in out) == idle, out
    assert verdict_of(out) == ("verdict: idle" if idle else "verdict: in use"), out


@pytest.mark.parametrize("act", ["0", "-5"])
def test_session_time_zero_or_negative_is_unknown_and_in_use(scratch, awk, act):
    out = run_script(scratch, awk, panes=f"100 {act} minicom\n")
    assert "  window pid 100 (minicom): minicom" in out and verdict_of(out) == "verdict: in use", out


@pytest.mark.parametrize("panes", ["100 x minicom\n100 {ago5000} minicom\n", "100 {ago5000} minicom\n100 x minicom\n"])
def test_window_in_two_sessions_with_an_unknown_time_is_in_use(scratch, awk, panes):
    out = run_script(scratch, awk, panes=panes)
    assert verdict_of(out) == "verdict: in use" and "), no key press" not in out, out


# dash's `echo` reads backslash escapes and stops all output at `\c`: board text must go through printf
@pytest.mark.parametrize(("busy", "odd"), [(100, 200), (200, 100), (7, 900), (900, 7)])
def test_backslash_c_in_a_child_does_not_hide_a_busy_window(scratch, awk, busy, odd):
    panes = f"{busy} {{ago20}} bash\n{odd} {{ago5000}} bash\n"
    ps_a = f"{busy} make all\n{odd} printf a\\cb\n"
    out = run_script(scratch, awk, panes=panes, ps_a=ps_a)
    assert f"  window pid {busy} (bash): make all" in out, out
    assert f"  window pid {odd} (bash), no key press for 83 min: printf a\\cb" in out, out
    assert "active: a program running in a tmux window" in out and verdict_of(out) == "verdict: in use", out


def test_backslash_c_in_a_session_name_does_not_hide_a_recent_client(scratch, awk):
    out = run_script(scratch, awk, clients="{ago900} /dev/pts/1 a\\cb\n{ago20} /dev/pts/0 default-0\n")
    assert "  /dev/pts/1 a\\cb idle 900 s" in out and "  /dev/pts/0 default-0 idle 20 s" in out, out
    assert "active: tmux client, 20 s ago" in out and verdict_of(out) == "verdict: in use", out


def test_backslash_c_in_another_login_command_is_shown_whole(scratch, awk):
    other = "7000 1 900 sshd-session: pi@pts/3\n7001 7000 50 printf a\\cb\n7002 7000 40 sleep 99\n"
    out = run_script(scratch, awk, ps_u=other)
    assert "printf a\\cb" in out and "  pid 7002, running 40 s: sleep 99" in out, out
    assert "active: 2 command(s) running for another login" in out, out


def test_idle_program_does_not_hide_a_recent_client(scratch, awk):
    out = run_script(scratch, awk, clients="{ago30} /dev/pts/0 other\n", panes=PANES_MINICOM % (1100, 1100))
    assert verdict_of(out) == "verdict: in use", out
    verdict, signals = inuse.parse_script_output(out)
    assert verdict == "in use"
    assert "board says: tmux window pid 100 (minicom): no key press for 18 min: minicom" in signals


# --- ssh terminals and ~/Uploads: the same 5 minutes; other logins always ---------------------------

WHO = "pi       pts/1        2026-11-27 10:00 {idle}        4321 (9.9.9.9)\n"


@pytest.mark.parametrize(
    ("idle", "active"), [("00:00", True), ("00:04", True), ("00:05", False), ("00:14", False), ("01:02", False)]
)
def test_ssh_terminal_at_300s(scratch, awk, idle, active):
    out = run_script(scratch, awk, who=WHO.replace("{idle}", idle))
    assert ("active: ssh terminal" in out) == active, out


@pytest.mark.parametrize(("age", "active"), [(200, True), (299, True), (301, False), (600, False)])
def test_uploads_at_300s(scratch, awk, age, active):
    out = run_script(scratch, awk, uploads_age_s=age)
    assert ("active: ~/Uploads change" in out) == active, out


def test_command_for_another_login_is_always_in_use(scratch, awk):
    other = "7000 1 90000 sshd-session: pi@pts/3\n7001 7000 86000 minicom -D /dev/ttyUSB1\n"
    out = run_script(scratch, awk, ps_u=other)
    assert "  pid 7001, running 86000 s: minicom -D /dev/ttyUSB1" in out, out
    assert "active: 1 command(s) running for another login" in out and verdict_of(out) == "verdict: in use"


@pytest.mark.parametrize(("age", "counted"), [(299, True), (300, False), (5000, False)])
def test_sftp_server_counts_for_5_minutes(scratch, awk, age, counted):
    """An sftp-server older than the same 5 minutes is an idle file-transfer session, not a command."""
    other = f"7000 1 90000 sshd-session: pi@notty\n7001 7000 {age} /usr/lib/openssh/sftp-server\n"
    out = run_script(scratch, awk, ps_u=other)
    assert ("running for another login" in out and "active:" in out) == counted, out


# --- the help window's pane (issue 36): tmux records each pane in utmp ------------------------------

HELP_START = "cat '/usr/share/fpgas-online-setup-pi/tmux-help'; exec tail -f /dev/null"
HELP_PANE = f"/dev/pts/1 tail {HELP_START}\n"
HELP_WHO = "pi       pts/1        2026-12-29 10:00   .          1868 (tmux(1868).%0)\n"  # made at the first login
PERSON_WHO = "pi       pts/0        2026-12-29 10:00   .          4321 (9.9.9.9)\n"  # a login's own terminal


def test_the_help_pane_alone_after_a_boot_is_idle(scratch, awk):
    """A just-booted Pi after its first login has gone: only the help window's pane, created seconds ago."""
    out = run_script(scratch, awk, who=HELP_WHO, pane_ttys=HELP_PANE, panes="1870 {ago60} tail\n")
    assert "left out of ssh terminals, the help window (setup-pi): pts/1 (tmux(1868).%0)" in out, out
    assert "active: ssh terminal" not in out and verdict_of(out) == "verdict: idle", out
    assert inuse.parse_script_output(out) == ("idle", [])


def test_a_person_beside_the_help_pane_is_still_in_use(scratch, awk):
    """A person's terminal that is not a pane, while the help pane exists: the pane is left out, the person counts."""
    out = run_script(scratch, awk, who=HELP_WHO + PERSON_WHO, pane_ttys=HELP_PANE + "/dev/pts/2 bash -l\n")
    assert "the help window (setup-pi): pts/1" in out and "  pts/0 (9.9.9.9) idle >= 0 s" in out, out
    assert "active: ssh terminal, 0 s ago" in out and verdict_of(out) == "verdict: in use", out
    verdict, signals = inuse.parse_script_output(out)
    assert verdict == "in use" and "board says: ssh terminal, 0 s ago" in signals


@pytest.mark.parametrize(
    "pane_ttys",
    [
        "/dev/pts/1 bash -l\n",  # a person's own window (a pane typed into, perhaps by tmux send-keys)
        f"/dev/pts/1 bash {HELP_START}\n",  # the help window respawned as a shell
        "/dev/pts/1 tail tail -f /var/log/syslog\n",  # a tail somebody started
        "/dev/pts/1 tail tail -f /usr/share/fpgas-online-setup-pi/tmux-help\n",  # somebody's tail of the help file
        f"/dev/pts/7 tail {HELP_START}\n",  # the help pane is another terminal: pts/1 only claims to be tmux's
        "",  # tmux lists no pane
    ],
)  # fmt: skip
def test_a_terminal_that_is_not_the_help_pane_still_counts(scratch, awk, pane_ttys):
    out = run_script(scratch, awk, who=HELP_WHO, pane_ttys=pane_ttys)
    assert "the help window" not in out and "active: ssh terminal, 0 s ago" in out, out
    assert verdict_of(out) == "verdict: in use", out


@pytest.mark.parametrize("error", [DENIED, "server exited unexpectedly\n"])
def test_when_tmux_cannot_list_its_panes_nothing_is_left_out(scratch, awk, error):
    out = run_script(scratch, awk, who=HELP_WHO, errors={"pane_ttys": error})
    assert "the help window" not in out and "active: ssh terminal, 0 s ago" in out, out
    assert verdict_of(out) == "verdict: in use", out


def test_the_summary_lines_keep_their_forms(scratch, awk):
    """What fpgas.online-e2e-tests parses: `verdict:`, `active:` and the five unknown markers. The new line starts
    with none of them, and no marker or parsed pattern matches it."""
    out = run_script(scratch, awk, who=HELP_WHO, pane_ttys=HELP_PANE)
    (line,) = [ln for ln in out.splitlines() if "help window" in ln]
    assert not line.startswith(("verdict:", "active:", " ")), line
    assert not any(p.match(line) for p in (*inuse._UNKNOWN_MARKERS, inuse._ACTIVE, inuse._VERDICT, inuse._CONN,
                                           inuse._TMUX_CLIENT, inuse._IDLE_WINDOW))  # fmt: skip


# --- the caller's own terminal (issue 52) -----------------------------------------------------------

NONCE = "a1B2c3D4e5F6g7H8"
# the caller's web terminal: sshd 8000 on pts/5 started the tmux client 8001 of session default-4, whose window
# has the pane pts/7 where the caller typed `tmux set-option -p @fo_self NONCE`. The pane is listed once per
# session of the group
MINE = {
    "self_panes": f"%3|/dev/pts/7|default-4|{NONCE}\n%3|/dev/pts/7|default-4|{NONCE}\n%0|/dev/pts/1||\n",
    "sessions": "default|default|0\ndefault-4|default|1\n",
    "self_clients": "8001|/dev/pts/5|default-4\n",
    "clients": "{ago5} /dev/pts/5 default-4\n",  # the caller just typed
    "ps_u": "8000 1 500 sshd-session: pi@pts/5\n8001 8000 500 tmux new-session -t default\n",
    "who": "pi pts/5 2026-12-29 10:00 . 8000 (10.0.0.1)\npi pts/7 2026-12-29 10:00 . 8002 (tmux(8002).%3)\n",
}
VISITOR = {  # a visitor in their own session default-6, on pts/9, who typed 20 s ago
    "clients": "{ago20} /dev/pts/9 default-6\n",
    "self_clients": "8101|/dev/pts/9|default-6\n",
    "sessions": "default-6|default|1\n",
    "ps_u": "8100 1 300 sshd-session: pi@pts/9\n8101 8100 300 tmux new-session -t default\n",
    "who": "pi pts/9 2026-12-29 10:05 . 8100 (10.0.0.1)\n",
}


def plus(case, extra):
    return {k: case.get(k, "") + extra.get(k, "") for k in {*case, *extra}}


def test_without_a_nonce_the_callers_terminal_counts_as_today(scratch, awk):
    out = run_script(scratch, awk, **MINE)
    assert "yours" not in out and "active: tmux client, 5 s ago" in out and verdict_of(out) == "verdict: in use", out


def test_the_callers_own_terminal_is_left_out(scratch, awk):
    out = run_script(scratch, awk, self_token=NONCE, **MINE)
    assert "left out as yours: tmux client /dev/pts/5 (session default-4), ssh terminal pts/5, its pane pts/7" in out
    assert "active:" not in out and verdict_of(out) == "verdict: idle", out
    assert inuse.parse_script_output(out)[0] == "idle"
    args = (scratch / "fake" / "tmux_args").read_text()  # its session's key presses do not count for the windows
    assert "#{?pane_dead,,#{?#{==:#{session_name},default-4},,#{pane_pid} #{session_activity}" in args, args


def test_a_visitor_beside_the_caller_is_in_use(scratch, awk):
    out = run_script(scratch, awk, self_token=NONCE, **plus(MINE, VISITOR))
    assert "left out as yours: tmux client /dev/pts/5" in out and "active: tmux client, 20 s ago" in out, out
    assert "active: ssh terminal, 0 s ago" in out and verdict_of(out) == "verdict: in use", out


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"self_panes": f"%3|/dev/pts/7|default-4|{NONCE}\n%5|/dev/pts/8|default-6|{NONCE}\n"}, "2 panes carry"),
        ({"self_panes": "%3|/dev/pts/7|default-4|someoneElse12345\n"}, "0 panes carry"),
        ({"self_panes": f"%3|/dev/pts/7||{NONCE}\n"}, "names no login session"),
        ({"sessions": "default-4|other|1\n"}, "not in the group of default"),
        ({"sessions": "default-4|default|1\n"}, "no session default lists the windows"),  # default was closed
        ({"sessions": "default|other|0\ndefault-4|default|1\n"}, "no session default lists the windows"),
        ({"self_panes": f"%3|/dev/pts/7|default|{NONCE}\n", "sessions": "default|default|1\n",
          "self_clients": "8001|/dev/pts/5|default\n"}, "names the shared session default"),
        ({"sessions": "default|default|0\ndefault-4|default|2\n"}, "tmux counts 2 clients attached"),
        ({"sessions": "default|default|0\ndefault-4|default|2\n",  # a visitor switched into the caller's session
          "self_clients": "8001|/dev/pts/5|default-4\n8101|/dev/pts/9|default-4\n"}, "has 2 clients"),
        ({"ps_u": "8000 1 500 bash\n8001 8000 500 tmux new-session -t default\n"}, "not started by an ssh login"),
        ({"ps_u": "8000 1 500 sshd-session: pi@pts/6\n8001 8000 500 tmux new-session -t default\n"},
         "not on the terminal of its client"),
        ({"self_clients": "8001|/dev/ttyAMA0|default-4\n"}, "no terminal for its client or pane"),
    ],
)  # fmt: skip
def test_when_a_check_fails_nothing_is_left_out(scratch, awk, change, why):
    out = run_script(scratch, awk, self_token=NONCE, **{**MINE, **change})
    assert "yours: nothing left out (" in out and why in out, out
    assert "left out as yours" not in out and verdict_of(out) == "verdict: in use", out


def test_tmux_failing_leaves_nothing_out(scratch, awk):
    out = run_script(scratch, awk, self_token=NONCE, **{**MINE, "self_panes": "", "sessions": "", "self_clients": ""},
                     errors={"self_panes": DENIED, "sessions": DENIED, "self_clients": DENIED})  # fmt: skip
    assert "yours: nothing left out (0 panes carry the nonce)" in out and verdict_of(out) == "verdict: in use", out


@pytest.mark.parametrize(
    "raw",
    ["a b c d e f g h i j k", "$(touch {mark})aaaaaaaaaaaa", "abcdefgh\nijklmnopqrs", "short", "a" * 65,
     'aaaaaaaa"bbbbbbbbbb', "aaaaaaaa\\bbbbbbbbbb", "aaaaaaaa;bbbbbbbbbb", "äöüäöüäöüäöüäöüäöü"],
)  # fmt: skip
def test_the_script_itself_treats_a_nonce_of_another_form_as_absent(scratch, awk, raw):
    """Whatever a caller puts between the quotes (short of a quote, which ends them): never left out, never run."""
    mark = scratch / "ran"
    out = run_script(scratch, awk, self_raw=raw.replace("{mark}", str(mark)), **MINE)
    assert "yours: nothing left out (the nonce is not of the form [A-Za-z0-9]{16,64})" in out, out
    assert verdict_of(out) == "verdict: in use" and not mark.exists(), out


@pytest.mark.parametrize(
    "bad", ["'", "abcdefgh'ijklmnop", " " * 20, "$(true)aaaaaaaaaaaa", "a\n" * 9, "short", "a" * 65]
)
def test_remote_script_refuses_a_nonce_of_another_form(bad):
    with pytest.raises(ValueError, match="16 to 64"):
        inuse.remote_script(self_token=bad)


def test_the_nonce_goes_between_the_quotes_once():
    s = inuse.remote_script(self_token=NONCE)
    assert s.count(f"\nself='{NONCE}'\n") == 1 and "\nself=''\n" not in s


class _ScriptText:
    """Stands in for importlib.resources.files(...) so that remote_script reads `text` as data/in_use.sh."""

    def __init__(self, text):
        self.text = text

    def joinpath(self, _name):
        return self

    def read_text(self):
        return self.text


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("\nself=''\n", "\nself=''\nself=''\n"),  # two lines next to each other share one newline
        ("\nself=''\n", "\nself=''\n\nself=''\n"),
        ("\nself=''\n", "\n"),
        ("\nself=''\n", "\nself='' \n"),
    ],
)  # fmt: skip
def test_the_self_line_must_be_one_whole_line(monkeypatch, old, new):
    text = resources.files("fpgas_online_mcp").joinpath("data/in_use.sh").read_text()
    assert text.count(old) == 1
    monkeypatch.setattr(inuse.resources, "files", lambda _package: _ScriptText(text.replace(old, new)))
    with pytest.raises(RuntimeError, match="exactly once"):
        inuse.remote_script(self_token=NONCE)


def test_the_new_lines_match_no_parsed_pattern(scratch, awk):
    """fpgas.online-e2e-tests parses `verdict:`, `active:` and the five unknown markers: untouched."""
    lines = []
    cases = [{"self_token": NONCE, **MINE}, {"self_token": "zz" * 8, **MINE}, {"self_raw": "x", **MINE}]
    for n, case in enumerate(cases):
        out = run_script(scratch / str(n), awk, **case)
        lines += [ln for ln in out.splitlines() if "yours" in ln]
    assert len(lines) == 3, lines
    patterns = (*inuse._UNKNOWN_MARKERS, inuse._ACTIVE, inuse._VERDICT, inuse._CONN, inuse._TMUX_CLIENT,
                inuse._IDLE_WINDOW)  # fmt: skip
    for line in lines:
        assert not line.startswith(("verdict:", "active:", " ")) and not any(p.match(line) for p in patterns), line


def test_no_single_awk_failure_with_a_nonce_hides_a_visitor(scratch):
    """The n-th awk of the script fails, for every n, while the caller's terminal is left out: never idle."""
    case, awk = {"self_token": NONCE, **plus(MINE, VISITOR)}, AWKS[0]
    assert verdict_of(run_script(scratch / "0", awk, **case)) == "verdict: in use"
    ran = len((scratch / "0/fake/awk_calls").read_text().splitlines())
    assert ran > 8
    for n in range(1, ran + 1):
        out = run_script(scratch / str(n), awk, awk_fails_at=n, **case)
        assert verdict_of(out) != "verdict: idle", (n, out)
        assert inuse.parse_script_output(out)[0] != "idle", (n, out)



def test_the_callers_terminal_is_left_out_where_who_does_not_list_it(scratch, awk):
    """sshd's terminal for the caller's login, missing from who: the not-in-who path leaves it out too."""
    case = {**MINE, "who": "pi pts/7 2026-12-29 10:00 . 8002 (tmux(8002).%3)\n", "ps_a": "1 sshd-session: pi@pts/5\n"}
    assert "pts/5 (not-in-who)" in run_script(scratch / "a", awk, **case)
    out = run_script(scratch / "b", awk, self_token=NONCE, **case)
    assert "left out as yours" in out and "pts/5 (not-in-who)" not in out, out


def test_a_help_shaped_pane_beside_a_person_leaves_the_person_in_use(scratch, awk):
    """A pane shaped like the help window is left out of the ssh terminals; the person beside it still counts by
    their own terminal, their tmux client and the program in their window."""
    out = run_script(scratch, awk, who=HELP_WHO + PERSON_WHO, pane_ttys=HELP_PANE + "/dev/pts/2 bash -l\n",
                     clients="{ago20} /dev/pts/0 default-2\n", panes=PANES_MINICOM % (200, 200))  # fmt: skip
    assert "the help window (setup-pi): pts/1" in out, out
    for signal in ("ssh terminal, 0 s ago", "tmux client, 20 s ago", "a program running in a tmux window"):
        assert f"active: {signal}" in out, out
    assert verdict_of(out) == "verdict: in use" and inuse.parse_script_output(out)[0] == "in use", out



# --- the list of recent ~/Uploads changes (issue 58) -----------------------------------------------------------


def listed_ages(out):
    m = re.search(r"^changes in ~/Uploads under 300 s \(s ago\): (.*)$", out, re.M)
    return m[1] if m else None


def test_every_change_under_the_window_is_listed_newest_first(scratch, awk):
    out = run_script(scratch, awk, uploads_age_s=100, uploads_extra=(30, 250, 400, 4000))
    got = listed_ages(out).split()
    want = [30, 100, 100, 250]  # f0, design.bit and the folder, f1; f2 and f3 are older than 300 s
    assert len(got) == len(want) and all(w <= int(g) <= w + 3 for g, w in zip(got, want, strict=True)), out
    assert got == sorted(got, key=int) and "active: ~/Uploads change" in out


def test_no_list_without_a_change_under_the_window(scratch, awk):
    out = run_script(scratch, awk, uploads_age_s=1000, uploads_extra=(2000,))
    assert listed_ages(out) is None and "newest change in ~/Uploads: 10" in out, out


def test_a_long_list_is_cut_at_twenty_and_says_so(scratch, awk):
    out = run_script(scratch, awk, uploads_age_s=200, uploads_extra=tuple(range(10, 35)))
    got = listed_ages(out)
    assert got.endswith(" and more") and len(got.removesuffix(" and more").split()) == 20, out
    verdict, signals = inuse.parse_script_output(out, (0.0, 300.0))
    assert verdict == "in use" and any("could not be read" in s for s in signals)


def test_the_list_feeds_the_rule(scratch, awk):
    """The caller's own two changes are left out; a visitor's earlier upload, minutes before, is not."""
    mine = run_script(scratch / "a", awk, uploads_age_s=60, uploads_extra=(62,))
    assert inuse.parse_script_output(mine, (58.0, 64.0))[0] == "idle", mine
    both = run_script(scratch / "b", awk, uploads_age_s=60, uploads_extra=(62, 200))
    verdict, signals = inuse.parse_script_output(both, (58.0, 64.0))
    assert verdict == "in use" and any("outside your upload window" in s for s in signals), both
