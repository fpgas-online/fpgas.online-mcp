"""The broker's ops: every tool call of the MCP front end (and the CLI) ends up here.

Handlers take (state, args, conn). Errors are BrokerError with a message that says what to do next;
the front end shows the message to the agent as an error result.

Claim resolution (connect, run, power_cycle): an explicit `claim_id` must be the live claim on that
board (the id is the authority: any holder may pass it). Without one, the board's live claim counts if
its id is among `claim_ids` (the ids the front end created and remembers) or was created on this
connection. No claim -> an error naming claim_board.

A Tiny Tapeout board is plugged into a welland Pi (its board page names which, read live):
connect and run use that Pi's ssh master, and its claim records the Pi so the board and the Pi
cannot be claimed by two holders at once.

allow_unoffered (board_status, claim_board): reach a welland Pi that is up but that the site does
not offer (its page is a 404; the site-wide password is used). claim_board stores it in the claim;
connect, run and power_cycle use the claim's value and never an argument.
"""

import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime

from . import fleet, guide, inuse, port_cycle, power
from .boards import (
    Board,
    BoardId,
    _chosen,
    fresh_board,
    has_tt_board,
    hold_text,
    hold_warning,
    host_changed,
    inventory,
    needs_option,
    not_offered,
    offered_note,
    port_facts,
    registry_facts,
    switch_port,
    tt_board_with_serial,
    tt_host,
    tt_serials_on,
    unoffered_refusal,
    welland_entry,
)
from .broker import Broker, Conn
from .cache import Entry
from .claims import Claim, ClaimConflict, ClaimGone, ClaimStore
from .inuse import not_offered_verdict
from .paths import PathTooLong
from .protocol import BrokerError
from .sites import SiteClient, SiteError
from .ssh import PortMismatch, SshManager, defuse, wrap_untrusted

log = logging.getLogger(__name__)

LIMIT = 4096
LIST_LIMIT = 8192  # list_boards: one site (welland ~46 boards) and most of all three fit uncut
LIST_COLUMNS = ["id", "type", "condition", "offered", "last_seen"]
SSH_DETAIL_LIMIT = 1024
RUN_LIMIT = 8192
RUN_HEADER_RESERVE = 512  # room for the run result's other fields next to the output
MAX_RUN_TIMEOUT_S = 600
OFFLINE = {"missing", "not connected"}
NO_FLEET = (
    "ps1 publishes no fleet or switch pages, so there are no fleet details or switch ports for ps1 boards; "
    "list_boards and board_status show what ps1 says"
)
MAX_PAGE = 1000


def _iso(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _now() -> str:
    return _iso(datetime.now(UTC))


def _short(s: str | None) -> str | None:
    """A site's ISO time to whole seconds UTC (shorter lists); left alone if it does not parse."""
    if not s:
        return s
    try:
        t = datetime.fromisoformat(s)
    except ValueError:
        return s
    return _iso(t if t.tzinfo else t.replace(tzinfo=UTC))


def compact(obj) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


def _size(obj) -> int:
    return len(compact(obj).encode())


MAX_SIGNALS_BYTES = 2000  # a refusal holds them and must keep the advice that follows them (4 KB in all)


def _wrapped_signals(signals: list[str]) -> str:
    """The in-use signals joined, at most MAX_SIGNALS_BYTES, and wrapped once as untrusted board text."""
    text = "; ".join(signals)
    if len(text.encode()) > MAX_SIGNALS_BYTES:
        text = text.encode()[:MAX_SIGNALS_BYTES].decode(errors="ignore") + " … (cut)"
    return wrap_untrusted(text)


@dataclass
class State:
    sites: SiteClient
    claims: ClaimStore
    ssh: SshManager
    inuse_check: Callable = inuse.check
    power_cycle: Callable = power.power_cycle
    cycle_port: Callable = port_cycle.cycle_port
    ports_cycling: set[tuple[int, int]] = field(default_factory=set)  # (switch, port) of running cycle_port calls
    conn_claims: dict[Conn, set[str]] = field(default_factory=dict)

    async def check(self, board: Board, ssh, sites, claim: Claim | None, **kw):
        """The in-use check with its signals joined and wrapped once as untrusted board text."""
        v = await self.inuse_check(board, ssh, sites, claim, **kw)
        return replace(v, signals=[_wrapped_signals(v.signals)] if v.signals else [])

    # --- holders seen ---------------------------------------------------------------------------

    def seen(self, conn: Conn) -> None:
        """A call from conn's holder (known only after its first request): `holder_connected` for RECENT_S."""
        if conn.holder is not None:
            self.claims.mark_seen(conn.holder)

    def gone(self, conn: Conn) -> None:
        """A connection closed: its own claim memory goes. The holder's mark ages out by itself: a front end closes
        an idle connection (issue 63), which says nothing about whether the session is there."""
        self.conn_claims.pop(conn, None)


# --- argument helpers -----------------------------------------------------------------------------


def _str(args: dict, key: str, required: bool = False) -> str | None:
    value = args.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise BrokerError("bad_request", f"{key} is required")
        return None
    if not isinstance(value, str):
        raise BrokerError("bad_request", f"{key} must be a string")
    return value.strip()


def _int(args: dict, key: str, default: int, lo: int, hi: int) -> int:
    value = args.get(key)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise BrokerError("bad_request", f"{key} must be a whole number from {lo} to {hi}")
    return value


def _bool(args: dict, key: str) -> bool:
    value = args.get(key)
    if value is None:
        return False
    if not isinstance(value, bool):
        raise BrokerError("bad_request", f"{key} must be true or false")
    return value


def _allow_unoffered(args: dict, board: Board) -> bool:
    """The allow_unoffered argument; refused for a board it does not cover (see boards.unoffered_refusal)."""
    allow = _bool(args, "allow_unoffered")
    if allow and (why := unoffered_refusal(board)) is not None:
        raise BrokerError("unoffered_not_covered", f"{why}; call again without allow_unoffered")
    return allow


def _offered_note(result: dict, board: Board, allow: bool) -> dict:
    """Add the offered_note when a Pi is reached with allow_unoffered although the site does not offer it."""
    if allow and board.offered is not True:
        result["offered_note"] = offered_note(board)
    return result


def _remembered(state: State, args: dict, conn: Conn) -> set[str]:
    ids = args.get("claim_ids") or []
    if not isinstance(ids, list):
        raise BrokerError("bad_request", "claim_ids must be a list")
    return {i for i in ids if isinstance(i, str)} | state.conn_claims.get(conn, set())


# --- views ----------------------------------------------------------------------------------------


def _claim_view(c: Claim, conn: Conn) -> dict:
    # who holds it, why, and an override's reason are a session's words, the caller's own or another's: wrapped
    view = {
        "holder": wrap_untrusted(c.holder),
        "purpose": wrap_untrusted(c.purpose),
        "expires": _iso(c.expires),
        "holder_connected": c.holder_connected,
    }
    if c.override_reason:
        view["override_reason"] = wrap_untrusted(c.override_reason)
    if c.allow_unoffered:  # shown to everyone: why a Pi the site does not offer is in use
        view["allow_unoffered"] = True
    view["claim_id"] = c.claim_id  # the id is the authority; shown to everyone (spec)
    if conn.holder is not None and c.holder == conn.holder:
        view["yours"] = True
    return view


def _board_view(b: Board, claim: Claim | None, conn: Conn, full: bool = False) -> dict:
    view = {
        "id": str(b.id),
        "type": b.type,
        "condition": b.condition,
        "offered": b.offered,
        "last_seen": _short(b.last_seen),
        "held": b.held,
    }
    if full:
        view.update({"boot_id": b.boot_id, "usb_serial": b.usb_serial, "as_of": _short(b.as_of)})
    view = {k: v for k, v in view.items() if v is not None}
    if b.stale:
        view["stale"] = True
    if claim is not None:
        view["claim"] = _claim_view(claim, conn)
    return view


def _verdict_view(v) -> dict:
    view = {"verdict": v.verdict, "signals": v.signals, "as_of": v.as_of}
    if v.verdict != "idle":
        view["note"] = "treat this board as in use"
    return view


async def _host_or_none(state: State, board: Board) -> BoardId | None:
    """The Pi of a Tiny Tapeout board, or None (another site's board, no Pi named, page unreadable)."""
    if board.site != "tinytapeout":
        return None
    try:
        return await tt_host(state.sites, board.name)
    except SiteError as e:
        log.info("cannot read the Pi of %s: %s", board.id, e)
        return None


async def _live_host(state: State, board: Board) -> BoardId | None:
    """The Pi a Tiny Tapeout board's live page names; an unreadable page is site_unavailable."""
    try:
        return await tt_host(state.sites, board.name)
    except SiteError as e:
        raise BrokerError(
            "site_unavailable",
            f"cannot read the board page of {board.id} to find its Pi: {wrap_untrusted(str(e))}; try again in a minute",
        ) from e


async def _pi_hold(state: State, board: Board, host: str | None) -> dict | None:
    """The hold on a board of the Pi this board is on: its own registry entry's, or for a Tiny Tapeout board (listed
    from its own site, which says nothing of holds) that of `host`, its Pi, in the welland registry. A registry that
    cannot be read is site_unavailable: whether a held board would be cut is not guessed. Read live, as _resolve
    reads a welland Pi's own entry: a hold put on just now must stop a claim's note and a power cycle (issue 39)."""
    if board.site != "tinytapeout" or not host:
        return board.held
    inv = await inventory(state.sites, "welland", live=True)
    if "welland" in inv.notes and inv.notes["welland"].startswith("unavailable"):
        raise BrokerError(
            "site_unavailable",
            f"cannot read the welland registry to see whether a board of {host}, the Pi of {board.id}, is held: "
            f"{inv.notes['welland']}; try again in a minute",
        )
    pi = next((b for b in inv.boards if str(b.id) == host), None)
    return pi.held if pi is not None else None


def _check_host(board: Board, claim: Claim, live: BoardId) -> None:
    """The claim must hold the Pi the board is on now (see boards.host_changed)."""
    if str(live) != claim.host:
        raise BrokerError("host_changed", host_changed(board.id, live, claim.host))


async def _ssh_target(state: State, board: Board, claim: Claim) -> tuple[BoardId, BoardId | None]:
    """(host to ssh to, via): the board itself, or for a Tiny Tapeout board its Pi (which the claim must
    hold) and the board."""
    if board.site != "tinytapeout":
        return board.id, None
    host = await _live_host(state, board)
    if host is None:
        raise BrokerError(
            "not_connected",
            f"the board page of {board.id} names no Pi: the board is not connected now; check board_status later "
            "or pick another board",
        )
    _check_host(board, claim, host)
    return host, board.id


def _conflict(e: ClaimConflict) -> BrokerError:
    return BrokerError(
        "claimed",
        f"{e.existing.board} is {e}; ask the user or pick another board. Never pass another holder's claim_id; "
        "ask the user instead",
    )


# --- board lookup ---------------------------------------------------------------------------------


def _ps1_not_offered(name: str) -> BrokerError:
    return BrokerError(
        "not_offered",
        f"ps1:{name} is not offered by ps1 right now (ps1 lists only the hosts it offers: it may be rebooting "
        "or taken on the website); try again later or pick another board",
    )


async def _resolve(state: State, args: dict, live: bool = True) -> Board:
    """The board in args. With `live` (every op that decides by one board's state), a welland Pi's or a ps1 host's
    state is read from its site now (boards.fresh_board), never from the cached list: just after a Reset that list can
    still say a restarting Pi is offered (issue 39). A site that cannot be read then fails the call; nothing falls
    back. A Tiny Tapeout board comes as listed (its condition from a status.json cached up to TTL_TT_STATUS_S): the
    ops decide nothing by it, and read its board page and status.json live where they act on them."""
    s = _str(args, "board", required=True)
    site = s.partition(":")[0] if ":" in s else None
    try:
        inv = await inventory(state.sites, site)
    except ValueError as e:
        raise BrokerError("bad_board", str(e)) from e
    down = [f"{k} ({v})" for k, v in inv.notes.items() if v.startswith("unavailable")]
    name = s.partition(":")[2]
    if (
        site == "ps1"
        and not down
        and switch_port("ps1", name)
        and BoardId("ps1", name) not in {b.id for b in inv.boards}
    ):
        raise _ps1_not_offered(name)
    try:
        board_id = BoardId.parse(s, [b.id for b in inv.boards])
    except ValueError as e:
        extra = f"; site(s) not answering now: {', '.join(down)}" if down else ""
        raise BrokerError("bad_board", f"{e}{extra}") from e
    found = next((b for b in inv.boards if b.id == board_id), None)
    if found is None:
        if down:
            raise BrokerError(
                "site_unavailable", f"cannot look up {board_id}: {'; '.join(down)}; try again in a minute"
            )
        raise BrokerError("bad_board", f"no such board {board_id}; use list_boards")
    if not live:
        return found
    try:
        fresh = await fresh_board(state.sites, found)
    except SiteError as e:
        raise BrokerError(
            "site_unavailable",
            f"cannot read the state of {found.id} from {found.site} now ({wrap_untrusted(str(e))}); not deciding "
            "from an older copy: try again in a minute",
        ) from e
    if fresh is None:
        if found.site == "ps1":
            raise _ps1_not_offered(found.name)
        raise BrokerError("bad_board", f"{found.id} is no longer listed by {found.site}; use list_boards")
    return fresh


def _claim_for(state: State, board: Board, args: dict, conn: Conn) -> Claim:
    live = state.claims.for_board(str(board.id))
    explicit = _str(args, "claim_id")
    if explicit is not None:
        if live is not None and live.claim_id == explicit:
            return live
        raise BrokerError(
            "no_claim",
            f"{explicit} is not a live claim on {board.id} (expired, released or for another board); "
            "call claim_board to take a claim",
        )
    if live is not None and live.claim_id in _remembered(state, args, conn):
        return live
    if live is not None:
        raise _conflict(ClaimConflict(live))
    raise BrokerError(
        "no_claim",
        f"you hold no claim on {board.id}: call claim_board first (it checks that nobody is using the board), "
        "or pass the claim_id you were given",
    )


# --- ops ------------------------------------------------------------------------------------------


def _row(b: Board) -> list:
    """One dense list_boards row in LIST_COLUMNS order (stale is a site-level flag)."""
    return [str(b.id), b.type, b.condition, b.offered, _short(b.last_seen)]


async def op_list_boards(state: State, args: dict, conn: Conn) -> dict:
    site = _str(args, "site")
    board_type = (_str(args, "board_type") or "").lower()
    condition = (_str(args, "condition") or "").lower()
    include_offline = args.get("include_offline", True) is not False
    try:
        inv = await inventory(state.sites, site)
    except ValueError as e:
        raise BrokerError("bad_request", str(e)) from e
    claims = {c.board: c for c in state.claims.all()}
    sites = {}
    for s, note in inv.notes.items():
        mine = [b for b in inv.boards if b.site == s]
        info = {"note": note, "boards": len(mine)}
        if mine:
            info["as_of"] = _short(min(b.as_of for b in mine))
        if any(b.stale for b in mine):
            info["stale"] = True
        sites[s] = info
    chosen = [
        b
        for b in inv.boards
        if (include_offline or b.condition not in OFFLINE)
        and board_type in (b.type or "").lower()
        and (not condition or b.condition.lower() == condition)
    ]
    conditions = sorted({b.condition for b in inv.boards})

    def build(n: int) -> dict:
        shown = chosen[:n]
        result = {"sites": sites, "conditions": conditions, "columns": LIST_COLUMNS, "boards": [_row(b) for b in shown]}
        mine = {str(b.id): _claim_view(claims[str(b.id)], conn) for b in shown if str(b.id) in claims}
        if mine:
            result["claims"] = mine
        if held := {str(b.id): b.held for b in shown if b.held}:
            result["held"] = held
        if n < len(chosen):
            result["more"] = f"… {len(chosen) - n} more boards not shown; filter with site, condition or board_type"
        return result

    # Too long: keep as many boards as fit (binary search), then say how many were left out.
    lo, hi = 0, len(chosen)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _size(build(mid)) <= LIST_LIMIT:
            lo = mid
        else:
            hi = mid - 1
    return build(lo)


async def op_board_status(state: State, args: dict, conn: Conn) -> dict:
    board = await _resolve(state, args)
    # Unlike claim_board, an option that does not cover the board is ignored, with the reason shown.
    asked = _bool(args, "allow_unoffered")
    refusal = unoffered_refusal(board) if asked else None
    allow = asked and refusal is None
    claim = state.claims.for_board(str(board.id))
    result = {"board": _board_view(board, claim, conn, full=True)}
    host = await _host_or_none(state, board)
    if host is not None:
        result["board"]["host"] = str(host)
    result["board"].update(await _welland_facts(state, board))
    if asked:
        result["allow_unoffered"] = allow  # the key also tells a newer front end that this broker knows the option
    _offered_note(result, board, allow)
    if args.get("check_use", True) is not False:
        if needs_option(board, allow):  # no ssh at all (see boards.needs_option)
            v = not_offered_verdict(board)
            verdict = replace(v, signals=[_wrapped_signals(v.signals)])
        else:
            verdict = await state.check(board, state.ssh, state.sites, None, allow_unoffered=allow)
        result["in_use"] = _verdict_view(verdict)
        if verdict.not_offered:
            result["not_offered"] = not_offered(board)
    if needs_option(board, allow):  # from the inventory, so also without the in-use check
        result["not_offered"] = not_offered(board)
    if refusal is not None:
        result["not_offered"] = f"allow_unoffered was ignored: {refusal}"
    return _fit_status(result)


async def _welland_facts(state: State, board: Board) -> dict:
    """A welland Pi's boot check, boards, fleet page (registry, cached) and switch port (read-only)."""
    if board.site != "welland":
        return {}
    try:
        entry = await welland_entry(state.sites, board.name)
    except SiteError:
        entry = None
    facts = registry_facts(entry) if entry else {}
    if "boot_check" in facts:
        facts["boot_check"]["at"] = _short(facts["boot_check"]["at"])
    serial = entry.get("serial") if entry else None
    port = await port_facts(state.sites, board.name, serial if isinstance(serial, str) else None)
    if port is not None:
        facts["switch_port"] = port
    return facts


def _fit_status(result: dict) -> dict:
    """Keep board_status within LIMIT: cut the boards' tests first, then the boards; never the verdict."""
    board = result["board"]
    if _size(result) <= LIMIT or not board.get("boards"):
        return result
    see = "; see fleet_page" if "fleet_page" in board else ""
    board["boards"] = [{k: v for k, v in b.items() if k != "tests"} for b in board["boards"]]
    board["cut"] = f"the boards' tests were cut at the size limit{see}"
    if _size(result) > LIMIT:
        del board["boards"]
        board["cut"] = f"the boards and their tests were cut at the size limit{see}"
    return result


async def _tt_state(state: State, board: Board) -> str | None:
    try:
        status, _ = await state.sites.tt_status(board.name, live=True)
    except SiteError:
        return None
    display = status.get("idle_display")
    value = display.get("state") if isinstance(display, dict) else None
    return value if isinstance(value, str) else None


def _override_for_hold(hold: dict | None, override: str | None, renew_id: str | None, verdict) -> bool:
    """Whether a new claim's override_reason was given for the hold that runs now (claims.Claim.held_at_claim).

    Only that override lets power_cycle cut a held board. One given when the in-use check said "in use" was
    given for that verdict, also when a hold ran at the same time: a claim that meets both counts as given
    for the in-use verdict, the stricter reading. A renewal records none (the claim keeps what it stored).
    """
    if not (hold and override) or renew_id is not None:
        return False
    return verdict is not None and verdict.verdict != "in use"


async def op_claim_board(state: State, args: dict, conn: Conn) -> dict:
    board = await _resolve(state, args)
    purpose = _str(args, "purpose", required=True)
    minutes = _int(args, "minutes", 30, 1, 240)
    override = _str(args, "override_reason")
    explicit = _str(args, "claim_id")
    allow = _allow_unoffered(args, board)
    existing = state.claims.for_board(str(board.id))
    renew_id = explicit
    if renew_id is None and existing is not None and existing.claim_id in _remembered(state, args, conn):
        renew_id = existing.claim_id
    if existing is not None and existing.claim_id != renew_id:
        raise _conflict(ClaimConflict(existing))
    if renew_id is not None and existing is None:
        raise BrokerError(
            "no_claim",
            f"{renew_id} is not a live claim on {board.id} (it may have expired); call claim_board without "
            "claim_id to take a new claim",
        )
    if renew_id is not None and allow and not existing.allow_unoffered:
        raise BrokerError(
            "bad_request",
            f"a renewal does not add allow_unoffered (it skips the in-use check): release {renew_id} and claim "
            f"{board.id} again with allow_unoffered",
        )

    verdict = None
    tt_state = None
    host = None
    if renew_id is None:
        # An unreadable page refuses the claim: a claim without its Pi would not keep the Pi's claims off.
        host = await _live_host(state, board) if board.site == "tinytapeout" else None
        key = str(host) if host else None
        other = state.claims.shared(str(board.id), key)
        if other is not None:  # before the slow in-use check: the same Pi is already claimed
            raise _conflict(ClaimConflict(other, shared=key or str(board.id)))
        if needs_option(board, allow):  # an override would give a claim that cannot reach the Pi either
            raise BrokerError("not_offered", f"not claimed: {await _not_offered_text(state, board, None)}")
        verdict = await state.check(board, state.ssh, state.sites, None, allow_unoffered=allow)
        if verdict.not_offered:  # an override would give a claim that cannot reach the Pi either
            raise BrokerError("not_offered", f"not claimed: {not_offered(board)}")
        if verdict.verdict != "idle" and override is None:
            signals = "; ".join(verdict.signals)
            raise BrokerError(
                "in_use",
                f"not claimed: the in-use check of {board.id} says {verdict.verdict}"
                + (f" ({signals})" if signals else "")
                + f" as of {verdict.as_of}. Pick another board or ask the user; only if the user says it is fine, "
                "claim again with override_reason saying why",
            )
        if board.site == "tinytapeout":
            tt_state = await _tt_state(state, board)
    # renewal: the claim's Pi as stored; a renewal keeps held_at_claim as stored, as it does override_reason
    hold = await _pi_hold(state, board, str(host) if host else (existing.host if existing else None))
    if conn.closed():  # the caller gave up during the check: a claim now would be one it never learns of
        log.info("not claiming %s: the client hung up during the in-use check", board.id)
        raise BrokerError("cancelled", "the claim call was cancelled; nothing was claimed")
    try:
        claim = await state.claims.claim(
            str(board.id),
            minutes,
            purpose,
            conn.holder or "unknown",
            claim_id=renew_id,
            override_reason=override if renew_id is None else None,
            tt_state_at_claim=tt_state,
            host=str(host) if host else None,
            allow_unoffered=allow,
            verdict_at_claim=verdict.verdict if verdict is not None else None,
            held_at_claim=hold_text(hold) if _override_for_hold(hold, override, renew_id, verdict) else None,
        )
    except ClaimConflict as e:
        raise _conflict(e) from e
    except ClaimGone as e:
        raise BrokerError(
            "no_claim",
            f"{e}: {e.claim_id} on {board.id} ended before it could be renewed; call claim_board "
            "without claim_id (it runs the in-use check again)",
        ) from e
    except ValueError as e:
        raise BrokerError("bad_request", str(e)) from e
    state.conn_claims.setdefault(conn, set()).add(claim.claim_id)
    result = {
        "claim_id": claim.claim_id,
        "board": claim.board,
        "holder": wrap_untrusted(claim.holder),
        "purpose": wrap_untrusted(claim.purpose),
        "started": _iso(claim.started),
        "expires": _iso(claim.expires),
        "renewed": renew_id is not None,
        "as_of": _now(),
        "next": "connect / run / power_cycle use this claim; keep claim_id to pass it after a restart; "
        "release_board when done",
    }
    if claim.override_reason:
        result["override_reason"] = wrap_untrusted(claim.override_reason)
    if claim.allow_unoffered:
        result["allow_unoffered"] = True
    if warning := hold_warning(hold):  # also when the Pi is offered for another board of it
        result["held"] = warning
    _offered_note(result, board, claim.allow_unoffered)
    if verdict is not None:
        result["in_use"] = _verdict_view(verdict)
    return result


async def op_release_board(state: State, args: dict, conn: Conn) -> dict:
    claim_id = _str(args, "claim_id", required=True)
    try:
        await state.claims.release(claim_id)
    except KeyError:
        raise BrokerError(
            "no_claim", f"{claim_id} is not a live claim (expired or already released); list_boards shows claims"
        ) from None
    for ids in state.conn_claims.values():
        ids.discard(claim_id)
    return {"released": claim_id, "as_of": _now()}


async def _tt_board_of_pi(state: State, board: Board) -> str | None:
    """The id of the Tiny Tapeout board on welland Pi `board`, if the sites can say which."""
    try:
        serials = [s for s in await tt_serials_on(state.sites, board.name) if s]
        if not serials:
            return None
        found = await tt_board_with_serial(state.sites, serials) or await tt_board_with_serial(
            state.sites, serials, live=True
        )
    except SiteError:
        return None
    return str(found.id) if found else None


async def _tt_instead(state: State, board: Board) -> str:
    slug = await _tt_board_of_pi(state, board)
    if slug:
        return f"claim and connect {slug} instead"
    return "claim and connect that board instead (find it with list_boards site tinytapeout)"


async def _use_tt_board(state: State, board: Board, lead: str) -> BrokerError:
    """A welland Pi that carries a Tiny Tapeout board and that welland does not list: use the board
    instead (its claim also holds this Pi and finds the password)."""
    return BrokerError(
        "use_tt_board",
        f"{lead}; this Pi is reached through its Tiny Tapeout board: {await _tt_instead(state, board)}",
    )


async def _unlisted_pi(state: State, board: Board, e: Exception) -> BrokerError | None:
    """The page of a welland Pi that carries a Tiny Tapeout board is a 404: see _use_tt_board; else None."""
    if not (isinstance(e, SiteError) and e.status == 404 and has_tt_board(board)):
        return None
    return await _use_tt_board(
        state, board, f"ssh to {board.id} failed: welland does not list this Pi (its page is a 404)"
    )


async def _not_offered_text(state: State, board: Board, claim: Claim | None) -> str:
    """Why this welland Pi cannot be reached without allow_unoffered, and what would help."""
    message = not_offered(board)
    if has_tt_board(board):
        message += f"; this Pi is reached through its Tiny Tapeout board: {await _tt_instead(state, board)}"
    if claim is not None and unoffered_refusal(board) is None:
        message += (
            "; connect, run and power_cycle use the claim's setting: release this claim and claim the board again "
            "with allow_unoffered"
        )
    return message


def _not_offered_error(board: Board, claim: Claim, e: Exception) -> BrokerError | None:
    """A welland Pi whose own page is a 404 (the site does not offer it) on a claim without
    allow_unoffered: say whether the option would help, else None."""
    if not (isinstance(e, SiteError) and e.status == 404 and board.site == "welland" and not claim.allow_unoffered):
        return None
    message = not_offered(board)
    if unoffered_refusal(board) is None:
        message += (
            "; connect, run and power_cycle use the claim's setting: release this claim and claim the board again "
            "with allow_unoffered"
        )
    return BrokerError("not_offered", message)


async def _gate(state: State, board: Board, claim: Claim) -> None:
    """Before any ssh for a claimed board (connect, run, power_cycle): a welland Pi the site does not
    offer needs the claim's allow_unoffered, decided from the inventory (a master left open by another
    claim must not let this one in). A Pi with a Tiny Tapeout board points to that board. A claim
    with allow_unoffered is checked again: the Pi may since have gone missing or onto the setup port."""
    if claim.allow_unoffered and board.site == "welland" and unoffered_refusal(board) is not None:
        if board.setup_port:
            now = "on the setup port"
        elif board.condition == "missing":
            now = "missing (not checking in)"
        else:
            now = f"in condition {board.condition}"
        raise BrokerError(
            "unoffered_not_covered", f"{board.id} is now {now}: allow_unoffered no longer covers it; release the claim"
        )
    if not needs_option(board, claim.allow_unoffered):
        return
    if has_tt_board(board):
        lead = f"{board.id} is not offered by welland and this claim has no allow_unoffered"
        raise await _use_tt_board(state, board, lead)
    raise BrokerError("not_offered", await _not_offered_text(state, board, claim))


def _ssh_error(board: Board, e: Exception, next_step: str) -> BrokerError:
    """ssh's own text can carry a host's pre-auth banner: log it all, show at most 1 KB of it wrapped."""
    detail = str(e)
    log.warning("ssh to %s failed: %s", board.id, detail)
    shown, _ = _fit_bytes(defuse(detail), SSH_DETAIL_LIMIT)
    return BrokerError("ssh", f"ssh to {board.id} failed: {wrap_untrusted(shown)}; {next_step}")


async def op_connect(state: State, args: dict, conn: Conn) -> dict:
    board = await _resolve(state, args)
    claim = _claim_for(state, board, args, conn)
    await _gate(state, board, claim)
    host, via = await _ssh_target(state, board, claim)
    try:
        info = await state.ssh.ensure_master(host, via=via, allow_unoffered=claim.allow_unoffered)
    except PathTooLong as e:
        raise BrokerError("path_too_long", f"{e}; tell the user") from e
    except PortMismatch as e:
        raise BrokerError("port_mismatch", f"{e}; tell the user") from e
    except ValueError as e:
        raise BrokerError("no_ssh", f"{e}; use board_status and the guide topic tinytapeout") from e
    except (RuntimeError, SiteError) as e:
        raise (
            await _unlisted_pi(state, board, e)
            or _not_offered_error(board, claim, e)
            or _ssh_error(board, e, "check board_status and retry later, or pick another board")
        ) from e
    result = {"board": str(board.id)}
    if via is not None:
        result["host"] = str(host)
    _offered_note(result, board, claim.allow_unoffered)
    return {
        **result,
        "claim_id": claim.claim_id,
        "alias": info.alias,
        "config": info.config_path,
        "ssh": info.ssh_line,
        "scp": info.scp_line,
        "include": f"to use plain `ssh {info.alias}`, the user can add this line at the top of ~/.ssh/config "
        f"(before any Host block, or ssh applies it only inside that block): {info.include_line}",
        "rules": "non-interactive commands only: never ssh -t, never kill or exit the shared tmux. A job that "
        "outlives one command goes in a new named window of tmux session `default`, and you keep "
        "your claim until it ends (guide ssh). The shared "
        "connection closes after 30 minutes unused (and on power_cycle): if the ssh line asks for a password or "
        "fails, call connect again",
        "as_of": _now(),
    }


def _fit_bytes(text: str, budget: int) -> tuple[str, bool]:
    data = text.encode()
    if len(data) <= budget:
        return text, False
    half = max(0, (budget - 64) // 2)
    head = data[:half].decode(errors="ignore")
    tail = data[len(data) - half :].decode(errors="ignore")
    return f"{head}\n[… {len(data) - 2 * half} bytes omitted …]\n{tail}", True


async def op_run(state: State, args: dict, conn: Conn) -> dict:
    board = await _resolve(state, args)
    command = _str(args, "command", required=True)
    timeout_s = _int(args, "timeout_s", 60, 1, MAX_RUN_TIMEOUT_S)
    claim = _claim_for(state, board, args, conn)
    await _gate(state, board, claim)
    host, via = await _ssh_target(state, board, claim)
    try:
        r = await state.ssh.run(host, command, timeout_s, via=via, allow_unoffered=claim.allow_unoffered)
    except PathTooLong as e:
        raise BrokerError("path_too_long", f"{e}; tell the user") from e
    except PortMismatch as e:
        raise BrokerError("port_mismatch", f"{e}; tell the user") from e
    except ValueError as e:
        raise BrokerError("no_ssh", str(e)) from e
    except (RuntimeError, SiteError) as e:
        raise (
            await _unlisted_pi(state, board, e)
            or _not_offered_error(board, claim, e)
            or _ssh_error(board, e, "check board_status and retry later")
        ) from e
    budget = RUN_LIMIT - RUN_HEADER_RESERVE - len(wrap_untrusted("").encode())
    output, cut = _fit_bytes(defuse(r.output), budget)
    result = {"board": str(board.id)}
    if via is not None:
        result["host"] = str(host)
    result |= {
        "exit_status": r.exit_status,
        "timed_out": r.timed_out,
        "truncated": r.truncated or cut,
        "as_of": _now(),
    }
    if r.remote_stopped:
        result["note"] = f"the command was stopped on the host after {timeout_s} s"
    elif r.timed_out:
        result["note"] = (
            "the command may still be running on the host (the host's timeout did not report back): check with "
            "`ps` through run before releasing the claim"
        )
    result["output"] = wrap_untrusted(output)
    return result


def _own_uploads(args: dict, claim: Claim, at: float) -> inuse.OwnUploads | None:
    """power_cycle's stated ~/Uploads windows, in seconds when the call arrived (the front end turns the stated times
    into these), bounded by inuse.own_uploads. One window comes as `own_upload_ages` [its end's age, its start's age]
    (as since issue 58, so a broker of then reads it too); several as `own_upload_windows`, a list of such pairs,
    oldest first (issue 61). Never both."""
    ages, windows = args.get("own_upload_ages"), args.get("own_upload_windows")
    if ages is not None and windows is not None:
        raise BrokerError("bad_request", "give own_upload_ages or own_upload_windows, not both")
    if ages is None and windows is None:
        return None
    if ages is not None and (not isinstance(ages, list) or len(ages) != 2):
        raise BrokerError("bad_request", "own_upload_ages must be a list of two numbers")
    if windows is not None and not isinstance(windows, list):
        raise BrokerError("bad_request", "own_upload_windows must be a list of [end age, start age] pairs")
    claim_age = (datetime.now(UTC) - claim.started).total_seconds()
    try:
        return inuse.own_uploads([ages] if ages is not None else windows, at, claim_age)
    except ValueError as e:
        raise BrokerError("bad_request", str(e)) from e


async def op_power_cycle(state: State, args: dict, conn: Conn) -> dict:
    at = time.monotonic()  # the moment the stated window's ages refer to (the check's clock)
    board = await _resolve(state, args)
    claim = _claim_for(state, board, args, conn)
    own = _own_uploads(args, claim, at)
    await _gate(state, board, claim)
    hold = await _pi_hold(state, board, claim.host)
    if hold and not (claim.override_reason and claim.held_at_claim == hold_text(hold)):
        raise BrokerError(
            "held",
            f"not power cycled: {hold_warning(hold)}. Ask the user; only if they agree, release this claim and claim "
            "again with override_reason saying so (an override given before this hold, or for an in-use board, does "
            "not count)",
        )
    live = await _host_or_none(state, board)
    if live is not None:  # before the slow in-use check; power_cycle checks again at the toggle
        _check_host(board, claim, live)

    def should_stop() -> bool:
        """The caller hung up, or the claim was released or expired, while the check ran."""
        live = state.claims.for_board(str(board.id))
        return conn.closed() or live is None or live.claim_id != claim.claim_id

    r = await state.power_cycle(
        board, claim, state.sites, state.ssh, inuse_check=state.check, should_stop=should_stop, own_uploads=own
    )
    out = {
        "board": str(board.id),
        "ok": r.ok,
        "message": r.message,
        "seconds_to_back": None if r.seconds_to_back is None else round(r.seconds_to_back),
        "retry_after": r.retry_after,
        "steps": r.steps,
        "as_of": _now(),
    }
    if own is not None:  # the windows as used, so a wrong one shows afterwards (and a front end knows we read them)
        used = [f"{round(lo)}-{round(hi)} s ago when the call arrived" for lo, hi in own.windows]
        out["own_upload"] = used[0] if len(used) == 1 else used
    return out


async def op_cycle_port(state: State, args: dict, conn: Conn) -> dict:
    """Cycle a welland switch port that no live board holds (port_cycle.py). No claim: there is no board."""
    if args.get("switch") is None or args.get("port") is None:
        raise BrokerError("bad_request", "switch and port are required (switch_ports lists them)")
    switch = _int(args, "switch", None, 1, 1000)
    port = _int(args, "port", None, 1, 1000)
    purpose = _str(args, "purpose", required=True)
    override = _str(args, "override_reason")
    watch_s = _int(args, "watch_s", port_cycle.DEFAULT_WATCH_S, 10, port_cycle.MAX_WATCH_S)
    host = f"welland:{port_cycle.host_name(switch, port)}"

    def should_stop() -> str | None:
        if conn.closed():
            return "the caller hung up"
        claim = next((c for c in state.claims.all() if c.key == host), None)
        return None if claim is None else f"{claim.board} is on it and is {ClaimConflict(claim)}"

    if (why := should_stop()) is not None:
        raise BrokerError("claimed", f"not cycling switch {switch} port {port}: {why}; ask the user")
    if (switch, port) in state.ports_cycling:
        raise BrokerError(
            "busy", f"switch {switch} port {port} is being cycled and watched by another call; wait for it"
        )
    log.info("cycle_port switch %s port %s by %s: %s (override: %s)", switch, port, conn.holder, purpose, override)
    state.ports_cycling.add((switch, port))
    try:
        result = await state.cycle_port(switch, port, state.sites, override, watch_s, should_stop=should_stop)
    except port_cycle.PortRefused as e:
        raise BrokerError("port_refused", str(e)) from e
    except SiteError as e:
        raise BrokerError(
            "site_unavailable",
            f"nothing was sent to the switch: {wrap_untrusted(str(e))}; the port's state must be read first",
        ) from e
    finally:
        state.ports_cycling.discard((switch, port))
    log.info("cycle_port switch %s port %s: %s", switch, port, result["message"])
    return {**result, "as_of": _now()}


async def op_guide(state: State, args: dict, conn: Conn) -> dict:
    try:
        return {"text": guide.fitted(_str(args, "topic"))}  # a front end that asks the broker shows 4 KB at most
    except ValueError as e:
        raise BrokerError("bad_request", str(e)) from e


async def op_claims(state: State, args: dict, conn: Conn) -> dict:
    """Every live claim (for the CLI)."""
    claims = []
    for c in state.claims.all():
        view = _claim_view(c, conn)
        view["board"] = c.board
        view["started"] = _iso(c.started)
        claims.append(view)
    return {"claims": claims, "as_of": _now()}


# --- fleet_details and switch_ports (welland's fleet and switch pages, read-only) -------------------


async def _fleet_host(state: State, args: dict) -> tuple[Board, BoardId, dict, list[dict], Entry]:
    """(board, its welland Pi, the Pi's registry entry, the registry, its cache entry) for the board in args.

    A Tiny Tapeout board resolves to the Pi its live board page names; ps1 has no fleet pages.
    """
    s = _str(args, "board", required=True)
    if s.partition(":")[0] == "ps1" and ":" in s:
        raise BrokerError("no_fleet", NO_FLEET)
    board = await _resolve(state, args, live=False)  # fleet keeps the cached registry and shows its as_of
    if board.site == "ps1":
        raise BrokerError("no_fleet", NO_FLEET)
    host = board.id
    if board.site == "tinytapeout":
        host = await _live_host(state, board)
        if host is None:
            raise BrokerError(
                "not_connected",
                f"the board page of {board.id} names no Pi: the board is not connected now, so there "
                "is no Pi "
                "to show; check board_status later",
            )
    try:
        machines, read = await state.sites.welland_registry()
    except SiteError as e:
        raise BrokerError(
            "site_unavailable", f"cannot read welland's registry: {wrap_untrusted(str(e))}; try again in a minute"
        ) from e
    entry = _chosen(machines).get(host.name)
    if entry is None or not isinstance(entry.get("serial"), str) or not entry["serial"]:
        raise BrokerError("bad_board", f"welland's registry has no serial for {host}; use list_boards")
    return board, host, entry, machines, read


def _fleet_head(board: Board, host: BoardId) -> dict:
    head = {"board": str(board.id)}
    if host != board.id:
        head["host"] = str(host)
    return head


async def op_fleet_details(state: State, args: dict, conn: Conn) -> dict:
    try:
        sections = fleet.parse_sections(args.get("sections"))
    except ValueError as e:
        raise BrokerError("bad_request", str(e)) from e
    limit = _int(args, "limit", fleet.DEFAULT_LIMIT, 1, MAX_PAGE)
    offset = _int(args, "offset", 0, 0, 1_000_000)
    board, host, entry, machines, registry = await _fleet_host(state, args)
    serial = entry["serial"]
    head = _fleet_head(board, host)
    try:
        data, cached = await state.sites.welland_machine(serial)
    except SiteError as e:
        if e.status != 404:
            raise BrokerError(
                "site_unavailable",
                f"cannot read welland's page of {host}: {wrap_untrusted(str(e))}; try again in a "
                "minute",
            ) from e
        if fleet.NOT_REGISTERED in str(e):  # the site has machine.json but not this Pi
            raise BrokerError(
                "not_registered",
                f"welland says {host} (serial {fleet.guard(serial, 'serial')}) is not registered: "
                "no host with this serial has "
                f"registered, though the registry still lists it; list_boards shows its condition, and the page "
                f"{fleet.guard(fleet.PAGE_URL.format(serial=serial), 'page')} what the site knows",
            ) from e
        # Any other 404: a site without machine.json yet. The registry entry, its switch row and the page.
        port, port_error, stale = None, None, registry.stale
        if "switch_port" in sections:
            try:
                switches, read = await state.sites.welland_switches()
                port = fleet.find_port(switches, serial, host.name)
                stale = stale or read.stale
            except SiteError as e2:
                port_error = f"cannot read welland's switches: {e2}"
        data = fleet.fallback(entry, port, port_error)
        head["as_of"] = _short(registry.as_of.isoformat())
        if stale:
            head["stale"] = True
    else:
        if cached.stale:
            head["stale"] = True
    return fleet.details(data, sections, fleet.hostnames(machines), offset, limit, head=head)


def _switch_arg(args: dict) -> int | str | None:
    value = args.get("switch")
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str):
        value = value.strip()
        return int(value) if value.isdigit() else value
    raise BrokerError("bad_request", "switch must be a switch number or name")


async def op_switch_ports(state: State, args: dict, conn: Conn) -> dict:
    site = _str(args, "site") or "welland"
    if site == "ps1":
        raise BrokerError("no_fleet", NO_FLEET)
    if site != "welland":
        raise BrokerError(
            "bad_request",
            "only welland publishes its switch ports (Tiny Tapeout boards are plugged into welland Pis: leave site "
            "out and pass board='tinytapeout:<slug>' for its Pi's port)",
        )
    switch = _switch_arg(args)
    port = _int(args, "port", None, 1, 1000)
    limit = None if args.get("limit") is None else _int(args, "limit", None, 1, MAX_PAGE)
    offset = _int(args, "offset", 0, 0, 1_000_000)
    head: dict = {}
    target = None
    registry_stale = False
    if _str(args, "board") is not None:
        board, host, entry, machines, registry = await _fleet_host(state, args)
        head = _fleet_head(board, host)
        target = (entry["serial"], host.name)
        registry_stale = registry.stale
    else:
        try:
            machines, registry = await state.sites.welland_registry()
            registry_stale = registry.stale
        except SiteError:
            machines = []  # only the host names of the machines column are lost: they show as serials
    try:
        switches, cached = await state.sites.welland_switches()
    except SiteError as e:
        raise BrokerError(
            "site_unavailable", f"cannot read welland's switches: {wrap_untrusted(str(e))}; try again in a minute"
        ) from e
    head["as_of"] = _short(cached.as_of.isoformat())
    if cached.stale or registry_stale:
        head["stale"] = True
    try:
        return fleet.switch_ports(
            switches,
            fleet.hostnames(machines),
            switch=switch,
            port=port,
            board=target,
            problems=args.get("problems") is True,
            unregistered=args.get("unregistered") is True,
            offset=offset,
            limit=limit,
            head=head,
        )
    except LookupError as e:
        raise BrokerError("not_found", f"{e.args[0]}; switch_ports without filters lists every port") from e


OPS = {
    "list_boards": op_list_boards,
    "board_status": op_board_status,
    "claim_board": op_claim_board,
    "release_board": op_release_board,
    "connect": op_connect,
    "run": op_run,
    "power_cycle": op_power_cycle,
    "cycle_port": op_cycle_port,
    "guide": op_guide,
    "claims": op_claims,
    "fleet_details": op_fleet_details,
    "switch_ports": op_switch_ports,
}


def register(broker: Broker, state: State) -> None:
    """Register every op, each marking its caller seen (`holder_connected`), and the connection hooks."""

    def bind(fn):
        async def handler(args: dict, conn: Conn):
            state.seen(conn)
            return await fn(state, args, conn)

        return handler

    for name, fn in OPS.items():
        broker.register(name, bind(fn))
    broker.on_connect = state.seen
    broker.on_disconnect = state.gone
