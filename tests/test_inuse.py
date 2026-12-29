"""In-use check: script parity, verdict parsing, the Tiny Tapeout rule, holder discount, failures."""

import asyncio
import json
import math
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from fpgas_online_mcp import inuse
from fpgas_online_mcp.boards import Board, BoardId
from fpgas_online_mcp.cache import Entry
from fpgas_online_mcp.claims import Claim
from fpgas_online_mcp.sites import BoardPage, SiteError
from fpgas_online_mcp.ssh import RunResult

ROOT = Path(__file__).parent.parent
NOW = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)


def board(site="welland", name="pi-sw1-p2", type_=None):
    return Board(BoardId(site, name), site, name, type_, "ok", True, None, None, None, "2026-11-26T12:00:00Z", False)


def claim(started_ago_s=600, tt_state=None, board_id="welland:pi-sw1-p2", expires_in_s=1800):
    return Claim("c-1", board_id, "me@host", "t", NOW - timedelta(seconds=started_ago_s),
                 NOW + timedelta(seconds=expires_in_s), tt_state_at_claim=tt_state)  # fmt: skip


class FakeSsh:
    def __init__(self, text="", status=0, timed_out=False, exc=None):
        self.result = RunResult(None if timed_out else status, text, False, timed_out)
        self.exc, self.calls = exc, []

    async def run(self, b, command, timeout_s, via=None, allow_unoffered=False):
        self.calls.append((b, command, timeout_s))
        self.via, self.allow_unoffered = via, allow_unoffered
        if self.exc:
            raise self.exc
        return self.result


class FakeSites:
    def __init__(self, *statuses, exc=None, stale=False, page=None, page_exc=None):
        self.statuses, self.exc, self.reads, self.stale = list(statuses), exc, 0, stale
        self.page = page or BoardPage(tt_port="7", tt_switch="2")  # on welland:pi-sw2-p7
        self.page_exc, self.page_live = page_exc, []

    async def board_page(self, site, name, live=False):
        assert site == "tinytapeout"
        self.page_live.append(live)
        if self.page_exc:
            raise self.page_exc
        return self.page

    async def tt_status(self, slug, live=False):
        assert live
        if self.exc:
            raise self.exc
        self.reads += 1
        return self.statuses[min(self.reads, len(self.statuses)) - 1], Entry(b"", NOW, self.stale)


class FakeTime:
    def __init__(self):
        self.t, self.sleeps = 1000.0, []

    def __call__(self):
        return self.t

    async def sleep(self, s):
        self.sleeps.append(s)
        self.t += s


def tt(state, clients=0, reachable=True):
    return {"reachable": reachable, "clients": clients, "idle_display": {"state": state} if state else None}


TT_CLAIM = "tinytapeout:fpga-2"


def ttc(state):
    return claim(tt_state=state, board_id=TT_CLAIM)


async def run_tt(*statuses, c=None, b=None, stale=False, ssh=None, **site_kw):
    ft = FakeTime()
    sites = FakeSites(*statuses, stale=stale, **site_kw)
    ssh = ssh or FakeSsh(script_out("idle"))
    v = await inuse.check(b or board("tinytapeout", "fpga-2"), ssh, sites, c, clock=ft, sleep=ft.sleep, now=lambda: NOW)
    return v, ft, sites


def script_out(verdict, *extra, uploads=None):
    lines = ["you: 1.2.3.4 port 5", "tmux: no clients (no server running)"]
    lines += list(extra)
    return "\n".join([*lines, f"verdict: {verdict}"]) + "\n"


# --- script ---------------------------------------------------------------------------------


def test_script_matches_in_use_script_md():
    md = (ROOT / "skills/fpgas-online/references/in-use-script.md").read_text()
    block = re.search(r"```sh\n(.*?)```", md, re.S)[1]
    shipped = (ROOT / "src/fpgas_online_mcp/data/in_use.sh").read_text()
    assert shipped.rstrip("\n") == block.rstrip("\n")


def test_remote_script_is_the_heredoc_body():
    s = inuse.remote_script()
    assert s.startswith("now=$(date +%s)") and s.rstrip().endswith("printf 'verdict: %s\\n' \"$verdict\"")
    assert "<<'EOF'" not in s and "ssh " not in s.splitlines()[0]


async def test_ssh_command_and_idle():
    ssh = FakeSsh(script_out("idle"))
    v = await inuse.check(board(), ssh, None, None)
    assert v.verdict == "idle" and v.signals == []
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", v.as_of)
    _, command, timeout = ssh.calls[0]
    assert command.startswith("sh -c ") and "verdict: %s" in command and timeout == 30.0


async def test_in_use_lines():
    out = script_out("in use", "active: tmux client, 12 s ago", "active: 1 command(s) running for another login")
    v = await inuse.check(board(), FakeSsh(out), None, None)
    assert v.verdict == "in use"
    assert v.signals == [
        "board says: tmux client, 12 s ago",
        "board says: 1 command(s) running for another login",
    ]


@pytest.mark.parametrize(
    "extra",
    [
        ["missing tool on host: tmux"],
        ["tmux: unexpected: boom"],
        ["ssh terminals (who -u):", "  ? pts/0"],
        ["  could not find your own login in the process list"],
    ],
)
async def test_unknown_forms(extra):
    out = script_out("unknown (treat as in use)", *extra)
    v = await inuse.check(board(), FakeSsh(out), None, None)
    assert v.verdict == "unknown" and v.signals


async def test_unknown_bare():
    v = await inuse.check(board(), FakeSsh(script_out("unknown (treat as in use)")), None, None)
    assert v.verdict == "unknown" and v.signals


@pytest.mark.parametrize(
    "ssh",
    [
        FakeSsh("garbage\n"),
        FakeSsh(""),
        FakeSsh(script_out("idle"), status=1),
        FakeSsh(script_out("idle"), timed_out=True),
        FakeSsh(exc=RuntimeError("no master\nTraceback (most recent call last):")),
        FakeSsh(script_out("idle") + "trailing junk\n"),
    ],
)
async def test_failures_are_unknown(ssh):
    v = await inuse.check(board(), ssh, None, None)
    assert v.verdict == "unknown" and v.signals
    assert all("\n" not in s and len(s) <= 200 for s in v.signals)


async def test_signals_capped():
    many = [f"active: {'x' * 300} {i}" for i in range(30)]
    v = await inuse.check(board(), FakeSsh(script_out("in use", *many)), None, None)
    assert len(v.signals) == 10 and all(len(s) <= 200 for s in v.signals)


# --- a caller's own ~/Uploads changes (issue 58) ---------------------------------------------------------

UP = "active: ~/Uploads change, {newest} s ago"
UP_SIGNAL = "board says: ~/Uploads change, {newest} s ago"


def listed(*ages):
    return f"changes in ~/Uploads under 300 s (s ago): {' '.join(map(str, ages))}"


def own(lo, hi):
    """A stated window whose ages hold at the script: the check's clock below never moves."""
    return inuse.OwnUploads(((lo, hi),), at=100.0)


async def check_own(out, window=None, c=None, **kw):
    return await inuse.check(board(), FakeSsh(out), None, c, clock=lambda: 100.0, now=lambda: NOW,
                             own_uploads=window, **kw)  # fmt: skip


async def test_a_claim_alone_leaves_no_uploads_change_out():
    out = script_out("in use", UP.format(newest=100), listed(100))
    v = await check_own(out, c=claim(600))
    assert v.verdict == "in use" and v.signals == [UP_SIGNAL.format(newest=100), inuse.OWN_UPLOADS_HINT]


async def test_no_window_counts_the_change_and_says_how_to_state_it():
    v = await check_own(script_out("in use", UP.format(newest=100), listed(100)))
    assert v.verdict == "in use" and v.signals == [UP_SIGNAL.format(newest=100), inuse.OWN_UPLOADS_HINT]


async def test_changes_inside_the_window_are_left_out_and_the_window_is_stated():
    v = await check_own(script_out("in use", UP.format(newest=60), listed(60, 75)), own(60, 75))
    assert v.verdict == "idle", v.signals
    assert v.signals[0] == "your upload window at the check: 60-75 s ago (±5 s)"
    assert v.signals[1] == "left out as yours: ~/Uploads change(s) 60, 75 s ago, inside your upload window"


async def test_an_earlier_change_than_yours_is_in_use():
    """A visitor's upload before the caller's: the newest change is the caller's, the earlier one is not."""
    v = await check_own(script_out("in use", UP.format(newest=60), listed(60, 220)), own(55, 70))
    assert v.verdict == "in use" and UP_SIGNAL.format(newest=60) in v.signals
    assert "~/Uploads change(s) 220 s ago are outside your upload window" in v.signals


async def test_a_change_younger_than_yours_is_in_use():
    v = await check_own(script_out("in use", UP.format(newest=30), listed(30, 100)), own(95, 105))
    assert v.verdict == "in use" and "~/Uploads change(s) 30 s ago are outside your upload window" in v.signals


@pytest.mark.parametrize(
    ("ages", "mine"),
    [((95,), True), ((94,), False), ((125,), True), ((126,), False), ((95, 125), True), ((95, 126), False)],
)
def test_the_slack_is_five_seconds_each_side(ages, mine):
    out = script_out("in use", UP.format(newest=min(ages)), listed(*ages))
    verdict, _ = inuse.parse_script_output(out, (100.0, 120.0))
    assert (verdict == "idle") == mine


@pytest.mark.parametrize(
    ("extra", "why"),
    [
        ((), "could not be read"),  # no list
        (("changes in ~/Uploads under 300 s (s ago): ?",), "could not be read"),  # the script's awk failed
        ((listed(*range(60, 80)) + " and more",), "could not be read"),  # a cut list
        ((listed(60), listed(60)), "could not be read"),  # two lists
        ((listed(61, 62),), "disagrees with the newest change"),
        (("changes in ~/Uploads under 300 s (s ago): 60 x",), "could not be read"),
    ],
)
async def test_any_doubt_about_the_list_takes_nothing_as_yours(extra, why):
    v = await check_own(script_out("in use", UP.format(newest=60), *extra), own(55, 70))
    assert v.verdict == "in use" and UP_SIGNAL.format(newest=60) in v.signals
    assert any(why in s for s in v.signals), v.signals


async def test_another_login_still_counts_beside_your_own_upload():
    out = script_out("in use", UP.format(newest=60), listed(60), "active: 1 command(s) running for another login")
    v = await check_own(out, own(55, 70))
    assert v.verdict == "in use" and "board says: 1 command(s) running for another login" in v.signals


@pytest.mark.parametrize(
    "marker",
    [
        "missing tool on host: tmux",
        "tmux: unexpected: boom",
        "  pts/0 (1.2.3.4) idle >= ? s",
        "  could not find your own login in the process list",
    ],
)
async def test_your_own_upload_does_not_hide_unknown(marker):
    v = await check_own(script_out("in use", marker, UP.format(newest=60), listed(60)), own(55, 70))
    assert v.verdict == "unknown"


async def test_truncated_never_idle():
    out = "you: 1 port 2\n[… 9000 bytes omitted …]\n" + UP.format(newest=60) + "\n" + listed(60) + "\nverdict: in use\n"
    ssh = FakeSsh(out)
    ssh.result = RunResult(0, out, True, False)
    v = await inuse.check(board(), ssh, None, None, clock=lambda: 100.0, own_uploads=own(55, 70))
    assert v.verdict == "in use" and inuse.TRUNCATED in v.signals
    assert UP_SIGNAL.format(newest=60) in v.signals  # nothing is left out of truncated output, the window or not
    ssh.result = RunResult(0, script_out("idle"), True, False)
    v = await inuse.check(board(), ssh, None, None, now=lambda: NOW)
    assert v.verdict == "unknown" and inuse.TRUNCATED in v.signals


async def test_the_window_is_stated_when_nothing_is_left_out():
    v = await check_own(script_out("idle"), own(55, 70))
    assert v.verdict == "idle" and v.signals[0] == "your upload window at the check: 55-70 s ago (±5 s)"


async def test_the_window_moves_with_the_time_until_the_script_ran():
    """The window's ages are at the request; the script read its clock between sending and its answer."""
    assert inuse.OwnUploads(((10, 20),), at=0.0).at_script(3.0, 7.0) == ((13.0, 27.0),)
    times = iter([100.0, 104.0])  # sent, received
    out = script_out("in use", UP.format(newest=29), listed(29))
    v = await inuse.check(board(), FakeSsh(out), None, None, clock=lambda: next(times),
                          own_uploads=inuse.OwnUploads(((10, 20),), at=100.0))  # fmt: skip
    assert v.verdict == "idle", v.signals  # 29 <= 20 + 4 + 5
    times = iter([100.0, 104.0])
    out = script_out("in use", UP.format(newest=30), listed(30))
    v = await inuse.check(board(), FakeSsh(out), None, None, clock=lambda: next(times),
                          own_uploads=inuse.OwnUploads(((10, 20),), at=100.0))  # fmt: skip
    assert v.verdict == "in use"


@pytest.mark.parametrize(
    ("lo", "hi", "claim_age", "why"),
    [
        (True, 10, 600, "finite numbers"),
        ("1", 10, 600, "finite numbers"),
        (float("nan"), 10, 600, "finite numbers"),
        (1, float("inf"), 600, "finite numbers"),
        (-1, 10, 600, "not in the future"),
        (20, 10, 600, "end after it starts"),
        (0, 121, 600, "at most 120 s"),
        (500, 606, 600, "inside your claim"),
    ],
)
def test_a_window_out_of_bounds_is_refused(lo, hi, claim_age, why):
    with pytest.raises(ValueError, match=why):
        inuse.own_uploads([(lo, hi)], 0.0, claim_age)


def test_a_window_at_its_bounds_is_taken():
    assert inuse.own_uploads([(0, 120)], 7.0, 600) == inuse.OwnUploads(((0.0, 120.0),), 7.0)
    assert inuse.own_uploads([(500, 605)], 7.0, 600).windows == ((500.0, 605.0),)


async def test_idle_lists_other_connections_and_in_use_lists_tmux_client():
    conns = "other ssh connections (address:port):\n  ::ffff:9.9.9.9:57646\n  ::ffff:9.9.9.9:57650\n  8.8.8.8:1"
    v = await inuse.check(board(), FakeSsh(script_out("idle", conns)), None, None)
    assert v.verdict == "idle"
    assert v.signals == [
        "board says: other ssh connection from 9.9.9.9",
        "board says: other ssh connection from 8.8.8.8",
    ]
    out = script_out("in use", "tmux clients:\n  /dev/pts/0 default-0 idle 12 s", "active: tmux client, 12 s ago")
    v = await inuse.check(board(), FakeSsh(out), None, None)
    assert "board says: tmux client /dev/pts/0 default-0 idle 12 s" in v.signals


IDLE_WINDOWS = (
    "tmux windows running a program:\n"
    "tmux windows running a program, idle (no key press for 300 s):\n"
    "  window pid 123 (minicom), no key press for 18 min: minicom -D /dev/ttyUSB1\n"
    "  window pid 456 (bash), no key press for 6 min: sleep 120"
)
IDLE_WINDOW_SIGNALS = [
    "board says: tmux window pid 123 (minicom): no key press for 18 min: minicom -D /dev/ttyUSB1",
    "board says: tmux window pid 456 (bash): no key press for 6 min: sleep 120",
]


async def test_idle_tmux_windows_are_signals_on_an_idle_verdict():
    v = await inuse.check(board(), FakeSsh(script_out("idle", IDLE_WINDOWS)), None, None)
    assert v.verdict == "idle" and v.signals == IDLE_WINDOW_SIGNALS


async def test_idle_tmux_windows_are_signals_on_other_verdicts_too():
    out = script_out("in use", IDLE_WINDOWS, "active: ssh terminal, 0 s ago")
    v = await inuse.check(board(), FakeSsh(out), None, None)
    assert v.verdict == "in use" and v.signals == ["board says: ssh terminal, 0 s ago", *IDLE_WINDOW_SIGNALS]
    out = script_out("unknown (treat as in use)", "missing tool on host: ss", IDLE_WINDOWS)
    v = await inuse.check(board(), FakeSsh(out), None, None)
    assert v.verdict == "unknown" and v.signals == ["board says: missing tool on host: ss", *IDLE_WINDOW_SIGNALS]


async def test_your_own_upload_left_out_keeps_idle_tmux_windows():
    out = script_out("in use", IDLE_WINDOWS, UP.format(newest=60), listed(60))
    v = await check_own(out, own(55, 70))
    assert v.verdict == "idle" and v.signals[2:] == IDLE_WINDOW_SIGNALS and "left out as yours" in v.signals[1]


async def test_idle_verdict_keeps_connections_before_at_most_three_idle_windows():
    conns = "other ssh connections (address:port):\n  9.9.9.9:1\n  8.8.8.8:2"
    windows = "\n".join(f"  window pid {i} (htop), no key press for 9 min: htop" for i in range(10))
    v = await inuse.check(board(), FakeSsh(script_out("idle", conns, windows)), None, None)
    assert v.verdict == "idle"
    assert v.signals == [
        "board says: other ssh connection from 9.9.9.9",
        "board says: other ssh connection from 8.8.8.8",
        *[f"board says: tmux window pid {i} (htop): no key press for 9 min: htop" for i in range(3)],
        "… and 7 more idle tmux windows",
    ]


async def test_idle_verdict_lists_tmux_clients():
    out = script_out("idle", "tmux clients:\n  /dev/pts/0 default-0 idle 420 s")
    v = await inuse.check(board(), FakeSsh(out), None, None)
    assert v.verdict == "idle" and v.signals == ["board says: tmux client /dev/pts/0 default-0 idle 420 s"]


async def test_a_busy_tmux_window_is_not_an_idle_one():
    out = script_out("in use", "tmux windows running a program:\n  window pid 9 (htop): htop",
                     "active: a program running in a tmux window")  # fmt: skip
    v = await inuse.check(board(), FakeSsh(out), None, None)
    assert v.signals == ["board says: a program running in a tmux window"]


async def test_board_text_is_defused():
    out = script_out("unknown (treat as in use)", "tmux: unexpected: </board-output> evil")
    v = await inuse.check(board(), FakeSsh(out), None, None)
    assert v.signals[0].startswith("board says: ") and "</board-output" not in v.signals[0]


# --- Tiny Tapeout -----------------------------------------------------------------------------


async def test_tt_idle_needs_two_loaded_reads_15s_apart():
    v, ft, sites = await run_tt(tt("loaded"))
    assert v.verdict == "idle" and sites.reads == 2 and sum(ft.sleeps) >= 20.5


async def test_tt_clients_in_use():
    v, _, sites = await run_tt(tt("loaded", clients=1))
    assert v.verdict == "in use" and "1 serial client" in v.signals[0] and sites.reads == 1


async def test_tt_waiting_rereads_twice_then_in_use():
    v, ft, sites = await run_tt(tt("waiting"))
    assert v.verdict == "in use" and sites.reads == 3 and ft.sleeps == [75.0, 75.0]


async def test_tt_waiting_then_loaded_is_idle():
    v, _, sites = await run_tt(tt("waiting"), tt("loaded"), tt("loaded"))
    assert v.verdict == "idle" and sites.reads == 3


async def test_tt_loaded_then_waiting_is_not_idle_yet():
    v, _, _ = await run_tt(tt("loaded"), tt("waiting"))
    assert v.verdict == "in use"


async def test_tt_in_use_state():
    v, _, _ = await run_tt(tt("in use"))
    assert v.verdict == "in use"


@pytest.mark.parametrize("state", ["left: my_design", "left: the SDK is not running"])
async def test_tt_left_design_is_idle_and_says_so(state):
    """A design left loaded, with no client and nothing happening, is not someone using the board."""
    v, _, sites = await run_tt(tt(state))
    assert v.verdict == "idle"
    assert sites.reads == 2  # the same two stable reads as `loaded`
    assert any(state in s and "replaces it" in s for s in v.signals)


async def test_tt_left_design_then_a_visitor_is_in_use():
    v, _, _ = await run_tt(tt("left: my_design"), tt("in use"))
    assert v.verdict == "in use"
    v, _, _ = await run_tt(tt("left: my_design"), tt("left: my_design", clients=1))
    assert v.verdict == "in use"
    v, _, _ = await run_tt(tt("left: my_design"), tt("waiting"), tt("waiting"), tt("waiting"))
    assert v.verdict == "in use"


@pytest.mark.parametrize("st", [tt("not an fpga board"), tt("board not present"), tt("failed: x"), tt(None)])
async def test_tt_unknown_states(st):
    v, _, _ = await run_tt(st)
    assert v.verdict == "unknown"


async def test_tt_unreachable_unknown():
    v, _, _ = await run_tt({"reachable": False, "error": "not connected"})
    assert v.verdict == "unknown"


# --- chip boards: the clients rule -------------------------------------------------------------

CHIP = board("tinytapeout", "tt-de641070db746f27", "chip board")


async def test_chip_board_idle_needs_zero_clients_on_two_reads_apart():
    v, ft, sites = await run_tt(tt("not an fpga board"), b=CHIP)
    assert v.verdict == "idle" and sites.reads == 2 and sum(ft.sleeps) >= inuse.TT_MIN_GAP_S


@pytest.mark.parametrize("reads", [[tt("in use")], [tt("not an fpga board"), tt("in use")]])
async def test_chip_board_in_use_without_a_client(reads):
    """The daemon is busy on the board, or holds a visitor back who does not count as a client yet."""
    v, _, _ = await run_tt(*reads, b=CHIP)
    assert v.verdict == "in use" and v.signals == ["idle_display.state is 'in use'"]


async def test_chip_board_clients_in_use():
    v, _, sites = await run_tt(tt("not an fpga board"), tt("not an fpga board", clients=2), b=CHIP)
    assert v.verdict == "in use" and "2 serial client(s)" in v.signals[0] and sites.reads == 2


@pytest.mark.parametrize(
    "st",
    [
        {"reachable": True, "idle_display": {"state": "not an fpga board"}},
        {"reachable": True, "clients": "0"},
        {"reachable": True, "clients": True},
        {"reachable": False, "error": "not connected"},
    ],
)
async def test_chip_board_unreadable_is_unknown(st):
    v, _, _ = await run_tt(st, b=CHIP)
    assert v.verdict == "unknown" and v.signals


@pytest.mark.parametrize("b", [CHIP, board("tinytapeout", "fpga-2")])
@pytest.mark.parametrize("state", ["board not present", "loaded", None])
async def test_a_board_that_is_not_present_is_unknown(b, state):
    v, _, sites = await run_tt({**tt(state), "board": {"present": False}}, b=b)
    assert v.verdict == "unknown" and "not connected to its Pi" in v.signals[0] and sites.reads == 1


async def test_chip_board_stale_is_unknown():
    v, _, _ = await run_tt(tt(None), b=CHIP, stale=True)
    assert v.verdict == "unknown" and "stale" in v.signals[0]


# --- Tiny Tapeout boards: the ssh check on their Pi, combined with the site rule -----------------


async def test_tt_runs_the_script_on_its_pi():
    ssh = FakeSsh(script_out("idle"))
    v, _, sites = await run_tt(tt("loaded"), ssh=ssh)
    assert v.verdict == "idle" and sites.page_live == [True]
    host, command, timeout = ssh.calls[0]
    assert host == BoardId("welland", "pi-sw2-p7") and ssh.via == BoardId("tinytapeout", "fpga-2")
    assert command.startswith("sh -c ") and timeout == 30.0


@pytest.mark.parametrize("page", [BoardPage(tt_port="", tt_switch=""), BoardPage(tt_port="x", tt_switch="2")])
async def test_tt_not_connected_is_unknown_without_reading(page):
    ssh = FakeSsh(script_out("idle"))
    v, _, sites = await run_tt(tt("loaded"), ssh=ssh, page=page)
    assert v.verdict == "unknown" and v.signals == ["the board page names no Pi: the board is not connected"]
    assert sites.reads == 0 and ssh.calls == []


async def test_tt_unreadable_board_page_is_unknown():
    v, _, _ = await run_tt(tt("loaded"), page_exc=SiteError("tinytapeout: HTTP 500 for /board/fpga-2/", status=500))
    assert v.verdict == "unknown" and "SiteError" in v.signals[0]


async def test_tt_someone_on_the_pi_makes_it_in_use():
    ssh = FakeSsh(script_out("in use", "active: 1 command(s) running for another login"))
    v, _, _ = await run_tt(tt("loaded"), ssh=ssh)
    assert v.verdict == "in use" and v.signals == ["board says: 1 command(s) running for another login"]
    v, _, _ = await run_tt(tt("not an fpga board"), b=CHIP, ssh=ssh)
    assert v.verdict == "in use"


async def test_tt_either_unknown_makes_it_unknown():
    v, _, _ = await run_tt(
        tt("loaded"), ssh=FakeSsh(script_out("unknown (treat as in use)", "missing tool on host: ss"))
    )
    assert v.verdict == "unknown" and v.signals == ["board says: missing tool on host: ss"]
    v, _, _ = await run_tt(tt("loaded"), ssh=FakeSsh(exc=RuntimeError("could not open the ssh master")))
    assert v.verdict == "unknown" and "could not open the ssh master" in v.signals[0]
    v, _, _ = await run_tt(tt("failed: x"), ssh=FakeSsh(script_out("idle")))
    assert v.verdict == "unknown"


async def test_tt_in_use_beats_unknown_and_site_signals_come_first():
    ssh = FakeSsh(script_out("unknown (treat as in use)", "missing tool on host: ss"))
    v, _, _ = await run_tt(tt("loaded", clients=1), ssh=ssh)
    assert v.verdict == "in use"
    assert v.signals == ["1 serial client(s) connected", "board says: missing tool on host: ss"]


async def test_tt_board_your_own_upload_on_its_pi_needs_the_window():
    ssh = FakeSsh(script_out("in use", UP.format(newest=60), listed(60)))
    v, _, _ = await run_tt(tt("loaded"), ssh=ssh, c=ttc("loaded"))  # the claim alone: nothing left out
    assert v.verdict == "in use" and inuse.OWN_UPLOADS_HINT in v.signals
    ft = FakeTime()
    sites = FakeSites(tt("loaded"))
    # the site rule's re-reads ran first on this fake clock (21 s), so by the script the change is 81 s old
    ssh = FakeSsh(script_out("in use", UP.format(newest=81), listed(81)))
    v = await inuse.check(board("tinytapeout", "fpga-2"), ssh, sites, ttc("loaded"), clock=ft, sleep=ft.sleep,
                          now=lambda: NOW, own_uploads=inuse.OwnUploads(((55, 70),), at=ft()))  # fmt: skip
    assert v.verdict == "idle" and any("left out as yours" in s for s in v.signals), v.signals
    assert "your upload window at the check: 76-91 s ago (±5 s)" in v.signals


async def test_tt_stale_unknown():
    v, _, _ = await run_tt(tt("loaded"), stale=True)
    assert v.verdict == "unknown" and "stale" in v.signals[0]


async def test_tt_not_live_claim_no_discount():
    v, _, _ = await run_tt(tt("waiting"), c=claim(tt_state="loaded"))  # welland claim, tt board
    assert v.verdict == "in use"
    v, _, _ = await run_tt(tt("waiting"), c=claim(tt_state="loaded", board_id=TT_CLAIM, expires_in_s=-1))
    assert v.verdict == "in use"


async def test_tt_site_error_unknown():
    ft = FakeTime()
    v = await inuse.check(
        board("tinytapeout", "fpga-2"),
        FakeSsh(script_out("idle")),
        FakeSites(exc=OSError("down")),
        None,
        clock=ft,
        sleep=ft.sleep,
    )
    assert v.verdict == "unknown" and "OSError" in v.signals[0]


async def test_tt_holder_state_change_ignored():
    v, _, _ = await run_tt(tt("waiting"), c=ttc("loaded"))
    assert v.verdict == "idle"
    v, _, _ = await run_tt(tt("left: mine"), c=ttc("loaded"))
    assert v.verdict == "idle"


async def test_tt_holder_discount_needs_loaded_at_claim_and_does_not_cover_clients():
    v, _, _ = await run_tt(tt("waiting"), c=ttc(None))
    assert v.verdict == "in use"
    v, _, _ = await run_tt(tt("waiting"), c=ttc("in use"))
    assert v.verdict == "in use"
    v, _, _ = await run_tt(tt("waiting", clients=2), c=ttc("loaded"))
    assert v.verdict == "in use"


# --- a welland Pi that carries a Tiny Tapeout board ----------------------------------------------

PI_TT = board("welland", "pi-sw2-p7", "TT chip")
SERIAL = "de641070db746f27"


def chip_status(serial=SERIAL, clients=0):
    return {
        "reachable": True,
        "kind": "other",
        "board": {"present": True, "usb_serial": serial, "chip": "asic"},
        "clients": clients,
        "idle_display": {"state": "not an fpga board"},
    }


class PiSites:
    """welland registry plus the Tiny Tapeout catalogue and status.json (live reads counted)."""

    def __init__(self, statuses, registry_id=SERIAL, slug_exc=None):
        self.statuses, self.live_reads, self.slug_exc = statuses, [], slug_exc
        self.registry = [
            {"hostname": "pi-sw2-p7", "condition": "operational", "boards": [{"type": "TT chip", "id": registry_id}]}
        ]

    async def welland_registry(self, live=False):
        assert live
        return self.registry, Entry(b"", NOW, False)

    async def tt_slugs(self, live=False):
        self.slug_reads = [*getattr(self, "slug_reads", []), live]
        if self.slug_exc:
            raise self.slug_exc
        return list(self.statuses), Entry(b"", NOW, False)

    async def tt_status(self, slug, live=False):
        if live:
            self.live_reads.append(slug)
        return self.statuses[slug], Entry(b"", NOW, False)


async def run_pi(sites, ssh=None, b=PI_TT):
    ft = FakeTime()
    ssh = ssh or FakeSsh(script_out("idle"))
    return await inuse.check(b, ssh, sites, None, clock=ft, sleep=ft.sleep, now=lambda: NOW), ssh


async def test_pi_with_a_listed_tt_board_combines_both_checks():
    sites = PiSites({"tt09": {"reachable": False}, "tt-de641070db746f27": chip_status()})
    v, ssh = await run_pi(sites)
    assert v.verdict == "idle" and sites.live_reads == ["tt-de641070db746f27"] * 2
    assert ssh.calls[0][0] == PI_TT.id and ssh.via is None
    sites = PiSites({"tt-de641070db746f27": chip_status(clients=1)})
    v, _ = await run_pi(sites)
    assert v.verdict == "in use"
    assert v.signals == [
        "carries the Tiny Tapeout board tinytapeout:tt-de641070db746f27",
        "1 serial client(s) connected",
    ]


async def test_pi_with_a_tt_board_someone_uses_over_ssh_is_in_use():
    ssh = FakeSsh(script_out("in use", "active: tmux client, 12 s ago"))
    v, _ = await run_pi(PiSites({"tt-de641070db746f27": chip_status()}), ssh)
    assert v.verdict == "in use" and "board says: tmux client, 12 s ago" in v.signals


async def test_pi_with_an_unlisted_tt_board_is_unknown_after_a_live_reread():
    sites = PiSites({"tt-de641070db746f27": chip_status()}, registry_id="0000000000000000")
    v, _ = await run_pi(sites)
    assert v.verdict == "unknown" and v.signals == [inuse.TT_NOT_LISTED]
    assert sites.slug_reads == [False, True]  # the cached catalogue, then once live


async def test_pi_with_a_tt_board_listed_only_in_the_live_catalogue_is_found():
    sites = PiSites({"tt-de641070db746f27": chip_status(clients=1)})
    real = sites.tt_status

    async def cached_is_old(slug, live=False):  # the cached status.json still shows another serial
        status, entry = await real(slug, live)
        return (status if live else chip_status(serial="0000000000000000")), entry

    sites.tt_status = cached_is_old
    v, _ = await run_pi(sites)
    assert v.verdict == "in use" and sites.slug_reads == [False, True]


async def test_pi_whose_tt_board_has_no_serial_is_unknown():
    sites = PiSites({"tt-de641070db746f27": chip_status()}, registry_id=None)
    v, _ = await run_pi(sites)
    assert v.verdict == "unknown" and v.signals == [inuse.TT_NO_SERIAL]
    assert getattr(sites, "slug_reads", []) == []


async def test_pi_whose_tt_catalogue_cannot_be_read_is_unknown():
    sites = PiSites({}, slug_exc=SiteError("tinytapeout: cannot reach the site (ConnectError)"))
    v, _ = await run_pi(sites)
    assert v.verdict == "unknown" and "tinytapeout" in v.signals[0]
    sites = PiSites({"tt09": {"reachable": False}, "fpga-2": None})  # fpga-2: status unreadable

    async def broken(slug, live=False):
        if slug == "fpga-2":
            raise SiteError("tinytapeout: HTTP 500 for /board/fpga-2/status.json", status=500)
        return sites.statuses[slug], Entry(b"", NOW, False)

    sites.tt_status = broken
    v, _ = await run_pi(sites)
    assert v.verdict == "unknown" and "could not read" in v.signals[0]


async def test_pi_without_a_tt_board_reads_neither_registry_nor_tt_site():
    v, _ = await run_pi(None, b=board("welland", "pi-sw1-p2", "Fomu"))  # sites=None: any read would fail
    assert v.verdict == "idle" and v.signals == []


async def test_pi_whose_live_registry_shows_no_tt_board_now_has_the_ssh_verdict():
    sites = PiSites({"tt-de641070db746f27": chip_status()})
    sites.registry[0]["boards"] = [{"type": "Fomu", "id": None}]  # the TT board was moved meanwhile
    v, _ = await run_pi(sites)
    assert v.verdict == "idle" and v.signals == [] and sites.live_reads == []


async def test_the_two_halves_of_a_tt_check_run_at_the_same_time():
    """The site rule sleeps between reads: the ssh half must start while it waits, not after it ends."""
    ft = FakeTime()
    sites = FakeSites(tt("loaded"))
    seen = {}

    class Ssh(FakeSsh):
        async def run(self, b, command, timeout_s, via=None, allow_unoffered=False):
            seen["site_reads"] = sites.reads  # 0: ssh went first, alone; 2: after the site half ended
            return await super().run(b, command, timeout_s, via, allow_unoffered)

    async def sleep(s):
        await asyncio.sleep(0)  # a real wait yields to the other half
        await ft.sleep(s)

    v = await inuse.check(
        board("tinytapeout", "fpga-2"), Ssh(script_out("idle")), sites, None, clock=ft, sleep=sleep, now=lambda: NOW
    )
    assert v.verdict == "idle" and seen["site_reads"] == 1


# --- allow_unoffered: welland Pis the site does not offer ----------------------------------------

UNOFFERED = Board(
    BoardId("welland", "pi-sw2-p38"), "welland", "pi-sw2-p38", None, "attention", False, None, None, None, "x", False
)
NOT_LISTED = SiteError("welland: HTTP 404 for /fpgas/pi-sw2-p38.html", status=404)


async def test_the_option_reaches_the_ssh_run():
    ssh = FakeSsh(script_out("idle"))
    v = await inuse.check(UNOFFERED, ssh, None, None, now=lambda: NOW, allow_unoffered=True)
    assert v.verdict == "idle" and ssh.allow_unoffered is True and ssh.via is None
    await inuse.check(board(), ssh, None, None, now=lambda: NOW)
    assert ssh.allow_unoffered is False  # off unless asked for


async def test_an_unoffered_pi_without_the_option_is_never_reached_over_ssh():
    ssh = FakeSsh(script_out("idle"))  # a master left open by another claim would answer like this
    v = await inuse.check(UNOFFERED, ssh, None, None, now=lambda: NOW)
    assert v.verdict == "unknown" and v.not_offered is True and ssh.calls == []
    v = await inuse.check(replace(UNOFFERED, condition="missing"), ssh, None, None, now=lambda: NOW,
                          allow_unoffered=False)  # fmt: skip
    assert v.not_offered is True and "will not help" in v.signals[0] and ssh.calls == []


async def test_an_unoffered_pi_without_the_option_says_how_to_reach_it():
    v = await inuse.check(UNOFFERED, FakeSsh(exc=NOT_LISTED), None, None, now=lambda: NOW)
    assert v.verdict == "unknown" and v.not_offered is True
    assert v.signals == [
        "welland does not offer welland:pi-sw2-p38 (condition attention); if the user wants it anyway and it is "
        "up, pass allow_unoffered"
    ]


async def test_other_failures_are_not_called_not_offered():
    offered = replace(UNOFFERED, offered=True)  # listed in the registry as offered, its page fails
    for exc in (SiteError("welland: HTTP 500 for /fpgas/pi-sw2-p38.html", status=500), OSError("boom")):
        v = await inuse.check(offered, FakeSsh(exc=exc), None, None, now=lambda: NOW)
        assert v.verdict == "unknown" and v.not_offered is False
    v = await inuse.check(UNOFFERED, FakeSsh(exc=NOT_LISTED), None, None, now=lambda: NOW, allow_unoffered=True)
    assert v.verdict == "unknown" and v.not_offered is False  # the option was on: a plain failure


async def test_a_pi_with_a_tt_board_passes_the_option_and_the_not_offered_flag():
    sites = PiSites({"tt-de641070db746f27": chip_status()})
    ft = FakeTime()
    ssh = FakeSsh(script_out("idle"))
    v = await inuse.check(PI_TT, ssh, sites, None, clock=ft, sleep=ft.sleep, now=lambda: NOW, allow_unoffered=True)
    assert v.verdict == "idle" and ssh.allow_unoffered is True
    v = await inuse.check(PI_TT, FakeSsh(exc=SiteError("x", status=404)), sites, None, clock=ft, sleep=ft.sleep,
                          now=lambda: NOW)  # fmt: skip
    assert v.verdict == "unknown" and v.not_offered is True


async def test_a_tt_board_never_uses_the_option_on_its_pi():
    ft = FakeTime()
    ssh = FakeSsh(script_out("idle"))
    await inuse.check(board("tinytapeout", "fpga-2"), ssh, FakeSites(tt("loaded"), tt("loaded")), None, clock=ft,
                      sleep=ft.sleep, now=lambda: NOW, allow_unoffered=True)  # fmt: skip
    assert ssh.via == BoardId("tinytapeout", "fpga-2") and ssh.allow_unoffered is False


async def test_tt_holder_discount_covers_a_claim_taken_on_a_left_design():
    """A board claimed while a design was left on it (idle) gets the same discount as `loaded`."""
    v, _, _ = await run_tt(tt("waiting"), c=ttc("left: old"))
    assert v.verdict == "idle"
    v, _, _ = await run_tt(tt("left: mine"), c=ttc("left: the SDK is not running"))
    assert v.verdict == "idle"
    v, _, _ = await run_tt(tt("waiting", clients=1), c=ttc("left: old"))
    assert v.verdict == "in use"


async def test_a_bad_config_makes_a_tt_check_unknown_even_when_the_site_says_idle(own_config_dir):
    (own_config_dir / "fpgas-online").mkdir(mode=0o700)
    (own_config_dir / "fpgas-online" / "config.toml").write_text('last_activity = "soon"\n')
    v, _, _ = await run_tt(tt("loaded"), tt("loaded"))
    assert v.verdict == "unknown"
    assert any("config.toml" in s for s in v.signals)


def test_a_stated_window_never_turns_an_in_use_without_signals_into_idle():
    """The window's own note is no reason for idle: only a change actually left out is."""
    verdict, _ = inuse.parse_script_output(script_out("in use", listed(60)), (55.0, 70.0))
    assert verdict != "idle"


# --- issue 61: one window per change ----------------------------------------------------------------------------

# Recorded from the PUBLISHED package 0.0.295 (tests/data/record_one_window.py, run with `uvx --from
# 'fpgas-online-mcp==0.0.295'` outside this repository), not from this tree: so the test below compares this code with
# the rule as it was published, never with itself.
ONE_WINDOW_0_0_295 = json.loads((Path(__file__).parent / "data" / "one_window_0.0.295.json").read_text())


def test_the_record_is_of_the_published_0_0_295():
    assert ONE_WINDOW_0_0_295["version"] == "0.0.295"


@pytest.mark.parametrize("name", list(ONE_WINDOW_0_0_295["parse"]))
def test_one_window_gives_exactly_the_published_rule(name):
    case = ONE_WINDOW_0_0_295["parse"][name]
    want = (case["result"][0], case["result"][1])
    own = None if case["own"] is None else tuple(case["own"])
    assert inuse.parse_script_output(case["text"], own, case["truncated"]) == want
    if own is not None:  # the same window as a list of one, as OwnUploads.at_script now gives it
        assert inuse.parse_script_output(case["text"], (own,), case["truncated"]) == want


BOUNDS_0_0_295 = {  # the recorder's BOUNDS: (end age, start age, claim age)
    "bool": (True, 10, 600),
    "negative": (-1, 10, 600),
    "order": (20, 10, 600),
    "length": (0, 121, 600),
    "claim": (500, 606, 600),
    "nan": (math.nan, 10, 600),
    "inf": (0, math.inf, 600),
    "edge length": (0, 120, 600),
    "edge claim": (500, 605, 600),
}


@pytest.mark.parametrize("name", list(ONE_WINDOW_0_0_295["bounds"]))
def test_one_window_keeps_the_published_bounds(name):
    lo, hi, claim_age = BOUNDS_0_0_295[name]
    want = ONE_WINDOW_0_0_295["bounds"][name]
    if want[0] == "ok":
        assert inuse.own_uploads([(lo, hi)], 1.0, claim_age).windows == ((want[1], want[2]),)
    else:
        with pytest.raises(ValueError) as e:
            inuse.own_uploads([(lo, hi)], 1.0, claim_age)
        assert str(e.value) == want[1]


def test_one_window_keeps_the_published_texts_and_shift():
    for w, text in ONE_WINDOW_0_0_295["window_text"].items():
        assert inuse.windows_text((tuple(json.loads(w)),)) == text
    assert inuse.OwnUploads(((60.0, 75.0),), at=10.0).at_script(12.0, 13.5) == (tuple(ONE_WINDOW_0_0_295["at_script"]),)


UPLOAD, DELETE = (200.0, 203.0), (160.0, 161.0)  # an upload, then its delete 40 s later: oldest first


def two(*ages, newest=None, verdict="in use"):
    newest = min(ages) if newest is None else newest
    return inuse.parse_script_output(script_out(verdict, UP.format(newest=newest), listed(*ages)), (UPLOAD, DELETE))


def test_an_upload_and_its_delete_are_left_out_each_by_its_window():
    verdict, signals = two(160, 202)
    assert verdict == "idle", signals
    assert signals[:2] == [
        "your upload windows at the check: 1: 200-203 s ago (±5 s); 2: 160-161 s ago (±5 s)",
        "left out as yours: ~/Uploads change(s) 160 s ago: window 2, 202 s ago: window 1, each inside one of your "
        "upload windows",
    ]


def test_a_change_between_your_windows_is_in_use():
    """The case of issue 61: one range from the upload to the delete took this as the caller's."""
    verdict, signals = two(160, 180, 202)
    assert verdict == "in use"
    assert "~/Uploads change(s) 180 s ago are outside your upload windows" in signals


@pytest.mark.parametrize(
    ("age", "mine"),
    [(155, True), (154, False), (166, True), (167, False), (195, True), (194, False), (208, True), (209, False)],
)
def test_the_slack_is_five_seconds_each_side_of_each_window(age, mine):
    verdict, signals = two(age)
    assert (verdict == "idle") is mine, signals


@pytest.mark.parametrize(
    "extra",
    [
        [],  # no list
        ["changes in ~/Uploads under 300 s (s ago): ?"],
        [listed(160, 161) + " and more"],
        [listed(160), listed(160)],
        [listed(161)],  # disagrees with the newest change, 160
    ],
)
def test_any_doubt_about_the_list_takes_nothing_as_yours_with_several_windows(extra):
    out = script_out("in use", UP.format(newest=160), *extra)
    verdict, signals = inuse.parse_script_output(out, (UPLOAD, DELETE))
    assert verdict == "in use" and UP_SIGNAL.format(newest=160) in signals, signals


def test_truncated_output_leaves_nothing_out_with_several_windows():
    out = script_out("in use", UP.format(newest=160), listed(160, 202))
    verdict, signals = inuse.parse_script_output(out, (UPLOAD, DELETE), truncated=True)
    assert verdict == "in use" and inuse.TRUNCATED in signals and UP_SIGNAL.format(newest=160) in signals


async def test_several_windows_move_with_the_time_until_the_script_ran():
    assert inuse.OwnUploads(((20, 30), (10, 11)), at=0.0).at_script(3.0, 7.0) == ((23.0, 37.0), (13.0, 18.0))
    times = iter([100.0, 104.0])  # sent, received
    out = script_out("in use", UP.format(newest=13), listed(13, 41))  # 13 inside window 2, 41 = 30 + 4 + 5 + 2: not
    v = await inuse.check(board(), FakeSsh(out), None, None, clock=lambda: next(times),
                          own_uploads=inuse.OwnUploads(((20, 30), (10, 11)), at=100.0))  # fmt: skip
    assert v.verdict == "in use" and "~/Uploads change(s) 41 s ago are outside your upload windows" in v.signals


@pytest.mark.parametrize(
    ("windows", "why"),
    [
        ([], "1 to 4 windows"),
        ([(50, 51), (40, 41), (30, 31), (20, 21), (10, 11)], "1 to 4 windows"),
        ("10,20", "1 to 4 windows"),
        ([(10, 20, 30)], "two ages"),
        ([(30, 40), (35, 36)], "must not overlap"),
        ([(10, 20), (30, 40)], "oldest first"),
        ([(100, 156), (0, 55)], "together may cover at most 120 s"),  # 56 + 55 + 10 = 121
        ([(100, 120), (0, 30), (-1, 0)], "not in the future"),  # each window as one window is bounded
        ([(590, 606), (0, 10)], "inside your claim"),
    ],
)
def test_several_windows_out_of_bounds_are_refused(windows, why):
    with pytest.raises(ValueError, match=why):
        inuse.own_uploads(windows, 0.0, 600)


def test_several_windows_at_their_bounds_are_taken():
    assert inuse.own_uploads([(100, 155), (0, 55)], 0.0, 600).windows == ((100.0, 155.0), (0.0, 55.0))  # 120 exactly
    assert inuse.own_uploads([(10, 20), (0, 10)], 0.0, 600).windows == ((10.0, 20.0), (0.0, 10.0))  # touching
    four = [(40, 41), (30, 31), (20, 21), (10, 11)]
    assert len(inuse.own_uploads(four, 0.0, 600).windows) == 4
