"""In-use check: the stage 1 script over the shared ssh master (welland, ps1), and for a Tiny
Tapeout board both that script on the welland Pi it is plugged into and the site's `status.json`
rule. Verdicts: idle, in use, unknown ("unknown" is never "idle").

Two checks combine as: in use if either says so, else unknown if either says so, else idle.

A caller's own ~/Uploads changes are left out only when it states them (issue 58): `OwnUploads`, one
window per change (issue 61), each from the change's start to its end, checked against every change the
script lists: each listed change must fall inside one of them. On Tiny
Tapeout the claim holder's `waiting` / `left: ...` after an idle state at claim time (`loaded` or
`left: ...`) is discounted. Every other signal still counts.
"""

import asyncio
import re
import shlex
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from importlib import resources
from typing import Literal

from . import config
from .boards import (
    Board,
    BoardId,
    carries_tt,
    needs_option,
    not_offered,
    tt_board_with_serial,
    tt_host,
    tt_serials_on,
)
from .claims import Claim
from .sites import SiteError
from .ssh import defuse

SCRIPT_TIMEOUT_S = 30.0
MAX_SIGNALS = 10
MAX_SIGNAL_LEN = 200
TT_MIN_GAP_S = 20.5  # the site caches status.json for 5 s: 15 s apart plus margin for the cache
TT_WAIT_S = 75.0
TT_MAX_READS = 10
TT_MAX_WAITING_READS = 3  # the first read plus two re-reads

MAX_OTHER_CONNECTIONS = 5
MAX_IDLE_WINDOWS = 3
TT_NOT_LISTED = "carries a Tiny Tapeout board the Tiny Tapeout site does not list"
TT_NO_SERIAL = "the Pi did not report its Tiny Tapeout board's serial, so web visitors cannot be checked"
TRUNCATED = "in-use output was truncated"
# A change is a caller's own when its age, as the script lists it, is inside the caller's stated window widened by
# this much on each side. Both are ages, each on one clock (the board's for the script, the caller's for its own), so
# the clocks' offset cancels; what is left: whole seconds on both sides (`date +%s` and the integer part of a file's
# time, up to 1 s each) and the time between the board's last write and the caller marking its upload done (one round
# trip through the site, normally under 1 s). The script's own start between the request and its answer is not
# slack: OwnUploads.at_script widens the window by exactly that.
UPLOADS_SLACK_S = 5
# The longest window a caller may state: the site copies a web upload to the board with a 10 s connect timeout and at
# most 45 s in all (fpgas.online-site pibup/src/pibup/views.py CONNECT_TIMEOUT, UPLOAD_TIMEOUT). The leg before it,
# from the browser to the site, has no bound there; as long again is an allowance, not a measured figure. A caller
# whose upload took longer states a window that is too short, and its own change then reads in use (the safe side). A
# longer maximum would let one statement cover others' changes.
MAX_OWN_WINDOW_S = 120
# The most windows a caller may state, one per change: an upload and its later delete are two; a second upload after a
# failed load, and its delete, make four. Together they may cover no more seconds than one window could (the slack of
# each window after the first counted in): several windows never cover more than one stated window can.
MAX_OWN_WINDOWS = 4
OWN_UPLOADS_HINT = "if that ~/Uploads change is your own upload, state its window (power_cycle's own_upload)"

_ACTIVE = re.compile(r"^active: (.*)$")
_UPLOADS_ACTIVE = re.compile(r"^~/Uploads change, (\d+) s ago$")
_UPLOADS_LIST = re.compile(r"^changes in ~/Uploads under \d+ s \(s ago\): (-?\d+(?: -?\d+)*)$")
_VERDICT = re.compile(r"^verdict: (idle|in use|unknown.*)$")
# Every `unknown=1` path in the script, and the line it prints (the verdict then reads "in use" if
# anything else is active, which hides the unknown, so we must see these lines ourselves):
#   missing tool        -> "missing tool on host: <tool>"
#   tmux unexpected     -> "tmux: unexpected: <text>"
#   who line unparsed   -> "  pts/N <host> idle >= ? s"
#   own login not found -> "  could not find your own login in the process list"
#   a command failed    -> "could not check: <what>"
# Truncated output is handled separately (never idle).
_UNKNOWN_MARKERS = (
    re.compile(r"^missing tool on host: "),
    re.compile(r"^tmux: unexpected: "),
    re.compile(r"^could not check: "),
    re.compile(r"^\s+pts/\S+ \S+ idle >= \? s$"),
    re.compile(r"^\s+could not find your own login"),
)
_CONN = re.compile(r"^  (\S+)$")
_TMUX_CLIENT = re.compile(r"^  (/dev/\S+ \S+ idle \d+ s)$")
# a program in a tmux window whose session had no key press for the last-activity window: not use, but the agent
# should tell the user what it would disturb
_IDLE_WINDOW = re.compile(r"^  window pid (\d+) \((.*?)\), no key press for (\d+) min: (.*)$")


@dataclass(frozen=True)
class Verdict:
    verdict: Literal["idle", "in use", "unknown"]
    signals: list[str] = field(default_factory=list)
    as_of: str = ""
    # unknown because the site does not offer this welland Pi (its page is a 404) and allow_unoffered
    # was off: overriding the verdict would not help, the claim could not reach the Pi anyway
    not_offered: bool = False


SCRIPT_WINDOW = f"win={config.DEFAULT_LAST_ACTIVITY_S};"  # the one place the script sets its window


SCRIPT_SELF = "\nself=''\n"  # the one place a caller's nonce goes (issue 52), between the quotes
SELF_TOKEN = re.compile(r"[A-Za-z0-9]{16,64}")  # the script checks the same form itself


def remote_script(window_s: int | None = None, self_token: str | None = None) -> str:
    """The heredoc body of data/in_use.sh (the file is the whole block from in-use-script.md), with its
    last-activity window set to `window_s`, by default config.toml's `last_activity`. That one value
    is every window the script has: tmux key presses, ssh terminals, ~/Uploads, sftp-server.

    `self_token`: the nonce a caller set on its own terminal's pane (`tmux set-option -p @fo_self <nonce>`), so
    that the script leaves that terminal out; see the script. ValueError unless it has the form the script
    accepts: it goes into the shell text."""
    text = resources.files("fpgas_online_mcp").joinpath("data/in_use.sh").read_text()
    start = text.index("<<'EOF'\n") + len("<<'EOF'\n")
    body = text[start : text.rindex("\nEOF") + 1]
    if body.count(SCRIPT_WINDOW) != 1:
        raise RuntimeError(f"data/in_use.sh must set {SCRIPT_WINDOW!r} exactly once")
    lines = body.split("\n")  # whole lines: two adjacent `self=''` lines share one newline in a substring count
    if lines.count(SCRIPT_SELF.strip()) != 1:
        raise RuntimeError(f"data/in_use.sh must set {SCRIPT_SELF.strip()!r} exactly once")
    if self_token is not None:
        if not SELF_TOKEN.fullmatch(self_token):
            raise ValueError("self_token must be 16 to 64 ASCII letters and digits")
        lines[lines.index(SCRIPT_SELF.strip())] = f"self='{self_token}'"
    window_s = config.last_activity_s() if window_s is None else window_s
    return "\n".join(lines).replace(SCRIPT_WINDOW, f"win={int(window_s)};")


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _tidy(signals: list[str]) -> list[str]:
    out = []
    for s in signals:
        s = " ".join(str(s).split())
        out.append(s if len(s) <= MAX_SIGNAL_LEN else s[: MAX_SIGNAL_LEN - 1] + "…")
    if len(out) > MAX_SIGNALS:
        out = [*out[: MAX_SIGNALS - 1], f"… and {len(out) - MAX_SIGNALS + 1} more signals"]
    return out


def _verdict(v: str, signals: list[str]) -> Verdict:
    return Verdict(v, _tidy(signals), _now_iso())  # type: ignore[arg-type]


def _board_text(text: str) -> str:
    """Mark a signal as carrying board text, with any '</board-output' neutralised."""
    return "board says: " + defuse(text)


def _section(lines: list[str], header: str) -> list[str]:
    """Indented lines that follow `header`."""
    for i, ln in enumerate(lines):
        if ln.startswith(header):
            out = []
            for item in lines[i + 1 :]:
                if not item.startswith("  "):
                    break
                out.append(item)
            return out
    return []


def _other_addresses(lines: list[str]) -> list[str]:
    seen: list[str] = []
    for ln in _section(lines, "other ssh connections"):
        m = _CONN.match(ln)
        if m:
            addr = m[1].rsplit(":", 1)[0].removeprefix("::ffff:")
            if addr not in seen:
                seen.append(addr)
    return seen


Window = tuple[float, float]


@dataclass(frozen=True)
class OwnUploads:
    """A caller's own changes to ~/Uploads, as it states them: one window per change, oldest first, each the ages the
    change's end (`lo`, the end of an upload, or a delete) and its start (`hi`) had when the request arrived, on the
    caller's clock; and `at`, that moment on the checking process's monotonic clock."""

    windows: tuple[Window, ...]
    at: float

    def at_script(self, sent: float, received: float) -> tuple[Window, ...]:
        """The windows when the script read its clock, somewhere between sending it and its answer."""
        return tuple((lo + (sent - self.at), hi + (received - self.at)) for lo, hi in self.windows)


def own_uploads(windows, at: float, claim_age_s: float) -> OwnUploads:
    """OwnUploads after its bounds: 1 to MAX_OWN_WINDOWS windows, each as _one_window bounds it; oldest first and not
    overlapping; and together covering at most MAX_OWN_WINDOW_S, with 2 * UPLOADS_SLACK_S counted for each window
    after the first. ValueError otherwise."""
    if not isinstance(windows, list | tuple) or not 1 <= len(windows) <= MAX_OWN_WINDOWS:
        raise ValueError(f"own_upload: state 1 to {MAX_OWN_WINDOWS} windows, one per change")
    for w in windows:
        if not isinstance(w, list | tuple) or len(w) != 2:
            raise ValueError("own_upload: each window is two ages, its end's and its start's")
    out = tuple(_one_window(lo_s, hi_s, claim_age_s) for lo_s, hi_s in windows)
    for (older_lo, _), (_, newer_hi) in zip(out, out[1:], strict=False):
        if newer_hi > older_lo:
            raise ValueError("own_upload: the windows must be oldest first and must not overlap")
    cover = sum(hi - lo for lo, hi in out) + 2 * UPLOADS_SLACK_S * (len(out) - 1)
    if len(out) > 1 and cover > MAX_OWN_WINDOW_S:
        raise ValueError(
            f"own_upload: the windows together may cover at most {MAX_OWN_WINDOW_S} s, counting "
            f"{2 * UPLOADS_SLACK_S} s for each window after the first"
        )
    return OwnUploads(out, at)


def _one_window(lo_s, hi_s, claim_age_s: float) -> Window:
    """One window after its bounds: numbers, 0 <= lo <= hi, at most MAX_OWN_WINDOW_S long, and inside the claim (its
    start no older than the claim, give or take UPLOADS_SLACK_S). ValueError otherwise."""
    for v in (lo_s, hi_s):
        if isinstance(v, bool) or not isinstance(v, int | float) or v != v or v in (float("inf"), float("-inf")):
            raise ValueError("own_upload: the window's ages must be finite numbers")
    if not 0 <= lo_s <= hi_s:
        raise ValueError("own_upload: the window must end after it starts, and not in the future")
    if hi_s - lo_s > MAX_OWN_WINDOW_S:
        raise ValueError(f"own_upload: a window may be at most {MAX_OWN_WINDOW_S} s long")
    if hi_s > claim_age_s + UPLOADS_SLACK_S:
        raise ValueError("own_upload: the window must be inside your claim (it starts before the claim did)")
    return float(lo_s), float(hi_s)


def _window_text(window: tuple[float, float]) -> str:
    lo, hi = window
    return f"{max(0, int(lo))}-{int(hi + 0.999)} s ago (±{UPLOADS_SLACK_S} s)"


def windows_text(windows: tuple[Window, ...]) -> str:
    """One window as _window_text gives it (the text since issue 58); several numbered from the oldest."""
    if len(windows) == 1:
        return _window_text(windows[0])
    return "; ".join(f"{i}: {_window_text(w)}" for i, w in enumerate(windows, 1))


def _as_windows(own) -> tuple[Window, ...]:
    """A caller's windows: one (lo, hi) pair, as before issue 61, or a sequence of them."""
    if isinstance(own[0], int | float):
        return ((own[0], own[1]),)
    return tuple((w[0], w[1]) for w in own)


def _own_uploads_rule(lines: list[str], newest: int, windows) -> tuple[bool, str]:
    """Whether every ~/Uploads change the script lists is inside one of the caller's windows (one pair, or several),
    and what to say. Any doubt (no list, `?`, a cut list, a list whose newest is not the newest change) is not."""
    windows = _as_windows(windows)
    found = [m for ln in lines if (m := _UPLOADS_LIST.match(ln.strip()))]
    if len(found) != 1:
        return False, "the list of ~/Uploads changes could not be read, so none is taken as yours"
    ages = [int(a) for a in found[0][1].split()]
    if min(ages) != newest:
        return False, "the list of ~/Uploads changes disagrees with the newest change, so none is taken as yours"
    inside = {a: _which_window(a, windows) for a in ages}
    outside = [a for a in ages if inside[a] is None]
    if len(windows) > 1 and outside:
        return False, f"~/Uploads change(s) {', '.join(map(str, outside))} s ago are outside your upload windows"
    if len(windows) > 1:
        each = ", ".join(f"{a} s ago: window {inside[a]}" for a in ages)
        return True, f"left out as yours: ~/Uploads change(s) {each}, each inside one of your upload windows"
    if outside:
        return False, f"~/Uploads change(s) {', '.join(map(str, outside))} s ago are outside your upload window"
    return True, f"left out as yours: ~/Uploads change(s) {', '.join(map(str, ages))} s ago, inside your upload window"


def _which_window(age: int, windows: tuple[Window, ...]) -> int | None:
    """The number (from 1, the oldest) of the first window, widened by UPLOADS_SLACK_S each side, that holds `age`."""
    for i, window in enumerate(windows, 1):
        lo, hi = window[0] - UPLOADS_SLACK_S, window[1] + UPLOADS_SLACK_S
        if lo <= age <= hi:
            return i
    return None


def parse_script_output(text: str, own=None, truncated: bool = False) -> tuple[str, list[str]]:
    """Read the script's output. `own`: the caller's own upload windows, as ages when the script read its clock
    (OwnUploads.at_script), or one (lo, hi) pair; a ~/Uploads change is left out only when every change the script
    lists is inside one of them.

    Truncated output is never idle: a script "in use" stays "in use" (nothing left out), anything else is unknown.
    """
    lines = text.splitlines()
    if not lines or not _VERDICT.match(lines[-1].strip()):
        return "unknown", ["the in-use script printed no verdict line"]
    script_verdict = _VERDICT.match(lines[-1].strip())[1]
    if truncated:
        own = None
    active, notes, left_out = [], [], False
    if own is not None:
        own = _as_windows(own)
    if own is not None and len(own) > 1:
        notes.append(f"your upload windows at the check: {windows_text(own)}")
    elif own is not None:
        notes.append(f"your upload window at the check: {_window_text(own[0])}")
    for ln in lines:
        m = _ACTIVE.match(ln.strip())
        if not m:
            continue
        up = _UPLOADS_ACTIVE.match(m[1])
        if up and own is not None:
            mine, why = _own_uploads_rule(lines, int(up[1]), own)
            if mine:
                left_out = True
                notes.append(why)
            else:
                active += [_board_text(m[1]), why]
        elif up:
            active += [_board_text(m[1]), OWN_UPLOADS_HINT]
        else:
            active.append(_board_text(m[1]))
    unknown = [_board_text(ln.strip()) for ln in lines if any(p.match(ln) for p in _UNKNOWN_MARKERS)]
    clients = [_board_text("tmux client " + m[1]) for ln in lines if (m := _TMUX_CLIENT.match(ln))]
    windows = [
        _board_text(f"tmux window pid {m[1]} ({m[2]}): no key press for {m[3]} min: {m[4]}")
        for ln in lines
        if (m := _IDLE_WINDOW.match(ln))
    ]
    if len(windows) > MAX_IDLE_WINDOWS:
        windows = [*windows[:MAX_IDLE_WINDOWS], f"… and {len(windows) - MAX_IDLE_WINDOWS} more idle tmux windows"]
    if truncated:
        if script_verdict == "in use":
            return "in use", [*active, *clients, TRUNCATED]
        return "unknown", [TRUNCATED, *unknown]
    if script_verdict.startswith("unknown"):
        return "unknown", [*unknown, *notes, *windows] or ["the in-use script could not check everything"]
    if active:
        return "in use", [*active, *clients, *notes, *windows]
    if unknown:
        return "unknown", [*unknown, *notes, *windows]
    if script_verdict == "idle" or left_out:
        # idle is not a promise: show who else is connected so the caller can ask the user
        others = [_board_text(f"other ssh connection from {a}") for a in _other_addresses(lines)]
        if len(others) > MAX_OTHER_CONNECTIONS:
            extra = len(others) - MAX_OTHER_CONNECTIONS
            others = [*others[:MAX_OTHER_CONNECTIONS], f"… and {extra} more ssh connection address(es)"]
        # tmux clients too (an idle client says someone may be reading); idle windows last
        return "idle", [*notes, *others, *clients, *windows]
    return "unknown", ["the in-use script gave an unreadable verdict"]


def _live_claim(board: Board, claim: Claim | None, now: Callable[[], datetime]) -> tuple[Claim | None, list[str]]:
    """The claim to discount for, or None plus a signal when a claim was given but is not live here."""
    if claim is None:
        return None, []
    if claim.board == str(board.id) and claim.expires > now():
        return claim, []
    return None, [f"claim {claim.claim_id} is not a live claim on this board; nothing discounted"]


def not_offered_verdict(board: Board) -> Verdict:
    """`unknown` for a welland Pi the site does not offer, checked without allow_unoffered (no ssh)."""
    return replace(_verdict("unknown", [not_offered(board)]), not_offered=True)


def _failed(exc: Exception) -> Verdict:
    return _verdict("unknown", [f"the check failed: {type(exc).__name__}: {exc}"])


async def _safe(check) -> Verdict:
    """Await one half of a combined check; a failure is that half's `unknown`, so the other half's
    signals are still shown."""
    try:
        return await check
    except Exception as exc:
        return _failed(exc)


def _combine(site: Verdict, ssh: Verdict) -> Verdict:
    """In use if either is, else unknown if either is, else idle; signals from both, the site's first."""
    verdicts = (site.verdict, ssh.verdict)
    verdict = "in use" if "in use" in verdicts else "unknown" if "unknown" in verdicts else "idle"
    v = _verdict(verdict, list(dict.fromkeys([*site.signals, *ssh.signals])))
    return replace(v, not_offered=site.not_offered or ssh.not_offered)


async def _check_ssh(
    board: Board,
    ssh,
    own: OwnUploads | None,
    clock: Callable[[], float],
    host: BoardId | None = None,
    allow_unoffered: bool = False,
) -> Verdict:
    """The script on the board's host: the board itself, or `host` (the Pi a Tiny Tapeout board is
    plugged into). `own`: the caller's stated ~/Uploads window. `allow_unoffered` reaches a welland Pi
    the site does not offer (never used for a Tiny Tapeout board's Pi)."""
    command = "sh -c " + shlex.quote(remote_script())
    sent = clock()
    if host is None:
        try:
            result = await ssh.run(board.id, command, SCRIPT_TIMEOUT_S, allow_unoffered=allow_unoffered)
        except SiteError as e:
            if e.status != 404 or board.site != "welland" or allow_unoffered:
                raise
            return not_offered_verdict(board)
    else:
        result = await ssh.run(host, command, SCRIPT_TIMEOUT_S, via=board.id)
    received = clock()
    if result.timed_out:
        return _verdict("unknown", [f"the in-use script timed out after {SCRIPT_TIMEOUT_S:g} s"])
    if result.exit_status != 0:
        return _verdict("unknown", [f"the in-use script exited with status {result.exit_status}"])
    window = own.at_script(sent, received) if own is not None else None
    verdict, signals = parse_script_output(result.output, window, bool(result.truncated))
    return _verdict(verdict, signals)


def _tt_state(status: dict) -> tuple[str | None, int | None]:
    display = status.get("idle_display")
    state = display.get("state") if isinstance(display, dict) else None
    clients = status.get("clients")
    if isinstance(clients, bool) or not isinstance(clients, int):
        clients = None
    return (state if isinstance(state, str) else None), clients


def _usable_status(status: dict, entry) -> str | None:
    """Why a status.json read cannot be used, or None."""
    if entry is not None and entry.stale:
        return "status.json is stale (the site could not be refreshed)"
    if status.get("reachable") is not True:
        return "the board is not reachable (no status from the site)"
    board = status.get("board")
    if isinstance(board, dict) and board.get("present") is False:
        return "the board is not connected to its Pi (board.present is false)"
    return None


def _idle_tt_state(state: str | None) -> bool:
    """Whether a Tiny Tapeout `idle_display.state` counts as idle: the idle display (`loaded`), or a
    design left on the board with nobody using it (`left: ...`)."""
    return isinstance(state, str) and (state == "loaded" or state.startswith("left:"))


async def _check_tt(board: Board, sites, claim: Claim | None, clock, sleep, now) -> Verdict:
    live, claim_notes = _live_claim(board, claim, now)
    holder_loaded = live is not None and _idle_tt_state(live.tt_state_at_claim)
    first_ok: float | None = None
    waiting = 0
    for _ in range(TT_MAX_READS):
        # live=True, never the tools' own 10 s cache: idle needs two reads at least TT_MIN_GAP_S apart, and two
        # answers from one cached copy would pass as two reads that say nothing new.
        status, entry = await sites.tt_status(board.name, live=True)
        if (why := _usable_status(status, entry)) is not None:
            return _verdict("unknown", [*claim_notes, why])
        state, clients = _tt_state(status)
        if clients is None or state is None:
            return _verdict("unknown", [*claim_notes, "status.json has no usable clients/idle_display.state"])
        if clients > 0:
            return _verdict("in use", [*claim_notes, f"{clients} serial client(s) connected"])
        note = list(claim_notes)
        if holder_loaded and (state == "waiting" or state.startswith("left:")):
            note = [_board_text(f"ignored the claim holder's own state change to {state!r}")]
            state = "loaded"
        if state == "in use":
            return _verdict("in use", [*claim_notes, "idle_display.state is 'in use'"])
        if state.startswith("left:"):
            # A design left loaded is not someone using the board: with no client and no activity for the
            # daemon's 60 s quiet time it is as idle as the idle display, and the next user replaces it.
            note = [
                *note,
                _board_text(f"a design is still on the board ({state}): nobody is using it; yours replaces it"),
            ]
            state = "loaded"
        if state == "waiting":
            waiting += 1
            first_ok = None
            if waiting >= TT_MAX_WAITING_READS:
                return _verdict(
                    "in use", [*claim_notes, "still 'waiting' after two re-reads: the board keeps being used"]
                )
            await sleep(TT_WAIT_S)
            continue
        if state != "loaded":
            return _verdict(
                "unknown", [*claim_notes, _board_text(f"idle_display.state is {state!r}, which is not idle")]
            )
        t = clock()
        if first_ok is None:
            first_ok = t
            await sleep(TT_MIN_GAP_S + 0.5)
            continue
        if t - first_ok >= TT_MIN_GAP_S:
            return _verdict("idle", note)
        await sleep(TT_MIN_GAP_S - (t - first_ok) + 0.5)
    return _verdict("unknown", [*claim_notes, "status.json never settled to a stable reading"])


async def _check_tt_clients(board: Board, sites, clock, sleep) -> Verdict:
    """Chip boards: idle only when `clients` (serial clients) is 0 and `idle_display.state` is not 'in use' on
    two reads at least TT_MIN_GAP_S apart. The daemon says 'in use' of any board, also while it is busy on the
    board or holds a visitor back, who is not in `clients` yet; its other states say nothing about use."""
    first_ok: float | None = None
    for _ in range(TT_MAX_READS):
        # live=True, never the tools' own 10 s cache: idle needs two reads at least TT_MIN_GAP_S apart, and two
        # answers from one cached copy would pass as two reads that say nothing new.
        status, entry = await sites.tt_status(board.name, live=True)
        if (why := _usable_status(status, entry)) is not None:
            return _verdict("unknown", [why])
        state, clients = _tt_state(status)
        if clients is None:
            return _verdict("unknown", ["status.json has no usable clients count"])
        if clients > 0:
            return _verdict("in use", [f"{clients} serial client(s) connected"])
        if state == "in use":
            return _verdict("in use", ["idle_display.state is 'in use'"])
        t = clock()
        if first_ok is not None and t - first_ok >= TT_MIN_GAP_S:
            return _verdict("idle", [])
        if first_ok is None:
            first_ok = t
        await sleep(TT_MIN_GAP_S - (t - first_ok) + 0.5)
    return _verdict("unknown", ["status.json never settled to a stable reading"])


async def _tt_site_rule(board: Board, sites, claim: Claim | None, clock, sleep, now) -> Verdict:
    if board.type == "chip board":
        return await _check_tt_clients(board, sites, clock, sleep)
    return await _check_tt(board, sites, claim, clock, sleep, now)


async def _check_tt_board(board: Board, ssh, sites, claim: Claim | None, clock, sleep, now, own=None) -> Verdict:
    """A Tiny Tapeout board: the site rule and the ssh script on its Pi, at the same time."""
    host = await tt_host(sites, board.name)
    if host is None:
        return _verdict("unknown", ["the board page names no Pi: the board is not connected"])
    site_verdict, ssh_verdict = await asyncio.gather(
        _safe(_tt_site_rule(board, sites, claim, clock, sleep, now)),
        _safe(_check_ssh(board, ssh, own, clock, host)),
    )
    return _combine(site_verdict, ssh_verdict)


async def _tt_rule_of_pi(board: Board, sites, clock, sleep, now) -> Verdict:
    """The site rule of the Tiny Tapeout board plugged into welland Pi `board`.

    When the live registry shows no such board now, an `idle` that leaves the ssh verdict alone. A
    board whose serial the Pi did not report, or that the Tiny Tapeout site does not list (after one
    live re-read of the catalogue: the cached one may predate the board), is `unknown`: nobody can
    tell whether a web visitor is on it, and unknown is never idle. No claim discount: a claim on
    the Pi is not one on the Tiny Tapeout board.
    """
    serials = await tt_serials_on(sites, board.name)
    if not serials:
        return _verdict("idle", [])
    if None in serials:
        return _verdict("unknown", [TT_NO_SERIAL])
    tt_board = await tt_board_with_serial(sites, serials) or await tt_board_with_serial(sites, serials, live=True)
    if tt_board is None:
        return _verdict("unknown", [TT_NOT_LISTED])
    v = await _tt_site_rule(tt_board, sites, None, clock, sleep, now)
    return _verdict(v.verdict, [f"carries the Tiny Tapeout board {tt_board.id}", *v.signals])


async def _check_pi_with_tt(
    board: Board, ssh, sites, claim: Claim | None, clock, sleep, now, allow_unoffered: bool = False, own=None
) -> Verdict:
    """A welland Pi that carries a Tiny Tapeout board: its ssh script and that board's site rule, so a
    web visitor on the Tiny Tapeout page blocks a claim on the Pi too."""
    site_verdict, ssh_verdict = await asyncio.gather(
        _safe(_tt_rule_of_pi(board, sites, clock, sleep, now)),
        _safe(_check_ssh(board, ssh, own, clock, allow_unoffered=allow_unoffered)),
    )
    return _combine(site_verdict, ssh_verdict)


async def check(
    board: Board,
    ssh,
    sites,
    claim: Claim | None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], object] = asyncio.sleep,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    allow_unoffered: bool = False,
    own_uploads: OwnUploads | None = None,
) -> Verdict:
    """Live in-use check of one board. Never raises: any failure gives an `unknown` verdict.

    `allow_unoffered` lets the script reach a welland Pi the site does not offer (the caller decides
    that the option applies); a Tiny Tapeout board ignores it (it reaches its Pi through `via`).
    `own_uploads`: the caller's stated ~/Uploads window (its `at` on `clock`); nothing else is left out."""
    try:
        if needs_option(board, allow_unoffered):  # from the inventory: never reuse another claim's master
            return not_offered_verdict(board)
        if board.site == "tinytapeout":
            return await _check_tt_board(board, ssh, sites, claim, clock, sleep, now, own_uploads)
        if carries_tt(board):
            return await _check_pi_with_tt(board, ssh, sites, claim, clock, sleep, now, allow_unoffered, own_uploads)
        return await _check_ssh(board, ssh, own_uploads, clock, allow_unoffered=allow_unoffered)
    except Exception as exc:
        return _failed(exc)
