"""Board identity and the merged inventory of the three sites. Read-only: no ssh, no in-use checks."""

import asyncio
import json
import math
import re
from dataclasses import dataclass, field

from .cache import Entry
from .sites import SITES, BoardPage, SiteClient, SiteError
from .untrusted import is_name, is_time, shown_id, wrap_untrusted

NOTES = {
    "welland": "every registered machine, including missing ones; fleet_details says why one is not offered",
    "ps1": "only hosts offered now; absence says nothing",
    "tinytapeout": "catalogue; condition from status.json",
}

# Every Tiny Tapeout board is plugged into a Pi of this site; the board page names which one.
TT_HOST_SITE = "welland"

# A welland Pi is up and running in these registry conditions (operational: offered unless held; attention: up
# but not offered, its boot check failed or found no board). `missing` stopped checking in; `checking` has not
# finished its boot check, or is restarting after a power cut (a Reset: no beat since). Neither is up.
UP = ("operational", "attention")
OFFERED_NOTE = (
    "not offered by the site (condition: {condition}): it may be under maintenance; use it only for what the user asked"
)
FLEET_PAGE = "https://welland.fpgas.online/fleet/{serial}/"

_WELLAND_NAME = re.compile(r"pi-sw([0-9]+)-p([0-9]+)")
_PS1_NAME = re.compile(r"pi([0-9]+)")
_POSITIVE = re.compile(r"[1-9][0-9]*")
_SERIAL = re.compile(r"[0-9A-Za-z]+")

# --- what passes unwrapped ------------------------------------------------------------------------
# What the sites say of a board reaches an agent wrapped as untrusted unless it has the form below: a Pi registers
# itself, and anyone can log in to a Pi (see fleet for the machine pages). A Board holds its fields as shown.
_A = re.ASCII
_HEX_ID = re.compile(r"(0x)?[0-9a-fA-F]{8,32}", _A)  # a board's id as its check read it (a DNA), a USB serial
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", _A)  # a boot id
# welland's registry (site views/fpgas.py CONDITION_KEYS, and "unknown" for none), ps1's and the Tiny Tapeout site's
CONDITIONS = ("operational", "attention", "missing", "checking", "unknown", "offered", "connected", "not connected")
# a registry board's type: the site's own titles (site management/fpga.py board_title, SNAPSHOT_KINDS)
TYPES = (
    "Acorn", "Arty A7", "NeTV2", "Fomu", "PCIe card", "TT FPGA", "TT chip", "TT board", "TT board, not identified",
    "not readable", "other", "no board",
)  # fmt: skip
# a boot check's result, a board's and a test's (site views/fpgas.py registry_json "check")
RESULTS = ("pass", "fail", "error", "missing", "verifying", "unknown")
# the checks' names (site management/check_groups.py GROUPS and ALIASES)
TESTS = (
    "jtag", "wiring", "flash", "ddr", "spram", "uart", "p2-uart", "p2-serial", "p2-gpio", "ethernet", "pcie-link",
    "pcie-bar0", "power-cycle", "rp1-pio", "scratch", "foboot", "foboot-after", "sdk", "dip-switches", "header",
    "pin-id", "spiflash",
)  # fmt: skip
POE_STATES = ("delivering", "searching", "fault", "disabled")


def _checked(value, ok) -> str | None:
    """A site's string as the tools show it: as it is when `ok` (a form or a set of words) says so, else wrapped.
    None and "" stay None: no text."""
    if value is None or value == "":
        return None
    text = str(value)
    good = text in ok if isinstance(ok, tuple) else ok.fullmatch(text) is not None
    return text if good else wrap_untrusted(text)


def _time(value) -> str | None:
    if value is None or value == "":
        return None
    text = str(value)
    return text if is_time(text) else wrap_untrusted(text)


@dataclass(frozen=True)
class BoardId:
    site: str
    name: str

    def __str__(self) -> str:
        """ "welland:pi-sw1-p2". A name a site gave that does not have its site's form comes wrapped as untrusted,
        wherever the tools put the id (such a board cannot be named as an argument: see parse)."""
        text = f"{self.site}:{self.name}"
        return text if is_name(self.site, self.name) else wrap_untrusted(text)

    @classmethod
    def parse(cls, s: str, known: list["BoardId"]) -> "BoardId":
        """The board an agent names. A name that does not have its site's form is refused (and echoed wrapped): it
        is not a board of ours, and the tools would pass it on into ssh, a page address or a power toggle."""
        s = s.strip()
        if ":" in s:
            site, _, name = s.partition(":")
            if site not in SITES:
                raise ValueError(f"unknown site {shown_id(site)}; sites are {', '.join(SITES)}")
            board_id = cls(site, name)
            if not is_name(site, name):
                raise ValueError(f"{board_id} is not a {site} board name; use list_boards")
            if known and board_id not in known:
                raise ValueError(f"no such board {board_id}; use list_boards")
            return board_id
        candidates = [b for b in known if b.name == s and is_name(b.site, b.name)]
        if len(candidates) == 1:
            return candidates[0]
        if not candidates:
            raise ValueError(f"no such board {shown_id(s)}; use list_boards")
        raise ValueError(f"{s} is ambiguous; use one of: {', '.join(str(b) for b in candidates)}")


def switch_port(site: str, name: str) -> tuple[int, int | None] | None:
    """(port, switch) a welland or ps1 board sits on, from its name (ps1 has one switch: None); else None.

    welland `pi-sw<switch>-p<port>`, ps1 `pi<port>`. The power toggle and the ssh port both come from
    here, so the port that is cycled and the host that ssh reaches can never disagree.
    """
    if site == "welland" and (m := _WELLAND_NAME.fullmatch(name)):
        return int(m[2]), int(m[1])
    if site == "ps1" and (m := _PS1_NAME.fullmatch(name)):
        return int(m[1]), None
    return None


def ssh_port(site: str, name: str) -> int | None:
    """The ssh port the site forwards to this board: welland `<switch><2-digit port>22` (pi-sw1-p2 ->
    10222), ps1 `(100+N)*100+22` (pi3 -> 10322). None when the name does not follow the pattern."""
    sp = switch_port(site, name)
    if sp is None:
        return None
    port, switch = sp
    if switch is None:
        return (100 + port) * 100 + 22
    return int(f"{switch}{port:02d}22") if switch > 0 and port < 100 else None


async def tt_host(sites: SiteClient, slug: str) -> BoardId | None:
    """The welland Pi a Tiny Tapeout board is plugged into, from its live board page; None when the page
    names none (no Pi reports the board: it is not connected).

    The page's switch and port come from the Pi's own registration; the Pi is `pi-sw<s>-p<p>`. Read
    live every time: boards move between Pis, so the 1-day page cache could name the wrong Pi. A
    SiteError propagates (the caller decides what an unreadable page means).
    """
    return tt_host_of(await sites.board_page("tinytapeout", slug, live=True))


def tt_switch_port(page: BoardPage) -> tuple[int, int] | None:
    """(switch, port) a Tiny Tapeout board page names, or None unless both are plain positive integers.

    The one parser for these attributes: the Pi lookup and the power toggle must agree on what the
    page says, so a value like "07" is refused by both rather than read differently.
    """
    switch, port = page.tt_switch or "", page.tt_port or ""
    if not (_POSITIVE.fullmatch(switch) and _POSITIVE.fullmatch(port)):
        return None
    return int(switch), int(port)


def tt_host_of(page: BoardPage) -> BoardId | None:
    """The welland Pi a Tiny Tapeout board page names (its switch and port), or None."""
    sp = tt_switch_port(page)
    return None if sp is None else BoardId(TT_HOST_SITE, f"pi-sw{sp[0]}-p{sp[1]}")


# A type the tools do not know, as a Board's type shows it (wrap_untrusted: an inner closer is defused, so the first
# closer ends it).
_WRAPPED_TYPE = re.compile(r'<board-output untrusted="true">.*?</board-output>', re.DOTALL)


def is_tt_type(value) -> bool:
    """A registry board type that is a Tiny Tapeout board's: the site's titles for one start "TT" ("TT FPGA",
    "TT chip", "TT board", ...). The one test, for a registry entry's type and for each part of a Board's type."""
    return str(value or "").strip().startswith("TT")


def has_tt_board(board: "Board") -> bool:
    """A welland Pi that the registry's own types say carries a Tiny Tapeout board. A type the tools do not know
    (wrapped) is left out: the advice given when a Pi is refused ("reached through its Tiny Tapeout board") follows
    this, so an agent is never pointed at a board the Pi does not have."""
    known = _WRAPPED_TYPE.sub(",", board.type or "")
    return board.site == "welland" and any(is_tt_type(t) for t in known.split(","))


def carries_tt(board: "Board") -> bool:
    """A welland Pi whose registry boards may include a Tiny Tapeout one: has_tt_board, or a type the tools do not
    know (wrapped), which may be a Tiny Tapeout board's. The in-use check uses this cautious reading and then reads
    the registry's own types (tt_serials_on), which a Pi without one passes as before."""
    return has_tt_board(board) or (board.site == "welland" and _WRAPPED_TYPE.search(board.type or "") is not None)


def host_changed(board: BoardId, live: BoardId, held: str | None) -> str:
    """Why a Tiny Tapeout claim no longer covers its board: the board is on another Pi than the claim holds.

    A claim holds the Pi the board was on when it was claimed (that Pi passed the in-use check and
    is the one other claims are kept off); a claim is never moved to a new Pi behind the holder's back.
    """
    return (
        f"{board} is now on {live} but this claim holds {held or 'no Pi'}; release this claim and claim the "
        "board again (that checks the new Pi)"
    )


@dataclass(frozen=True)
class Board:
    id: BoardId
    site: str
    name: str
    type: str | None
    condition: str
    offered: bool | None
    last_seen: str | None
    boot_id: str | None
    usb_serial: str | None
    as_of: str
    stale: bool
    setup_port: bool = False  # welland: on the setup port, being set up
    held: dict | None = None  # welland: {board, until, by, why}: the site keeps that board of the Pi from visitors

    def to_dict(self) -> dict:
        return {
            "id": str(self.id),
            "site": self.site,
            "name": self.name,
            "type": self.type,
            "condition": self.condition,
            "offered": self.offered,
            "last_seen": self.last_seen,
            "boot_id": self.boot_id,
            "usb_serial": self.usb_serial,
            "as_of": self.as_of,
            "stale": self.stale,
            "setup_port": self.setup_port,
            "held": self.held,
        }


@dataclass
class Inventory:
    boards: list[Board] = field(default_factory=list)
    notes: dict[str, str] = field(default_factory=dict)


def _board(site: str, name: str, entry: Entry, *, stale: bool | None = None, **fields) -> Board:
    values = {"type": None, "offered": None, "last_seen": None, "boot_id": None, "usb_serial": None}
    values.update(fields)
    return Board(
        BoardId(site, name),
        site,
        name,
        as_of=entry.as_of.isoformat(),
        stale=entry.stale if stale is None else stale,
        **values,
    )


def _rank(machine: dict) -> tuple:
    """Order duplicates: a non-missing entry beats a missing one, then the most recently seen."""
    return (machine.get("condition") != "missing", str(machine.get("last_seen") or ""))


def _chosen(machines: list[dict]) -> dict[str, dict]:
    """One registry entry per hostname (see _rank)."""
    chosen: dict[str, dict] = {}
    for m in machines:
        name = m.get("hostname")
        if isinstance(name, str) and name and (name not in chosen or _rank(m) > _rank(chosen[name])):
            chosen[name] = m
    return chosen


def _held(machine: dict) -> dict | None:
    """The hold on a board of a machine (the registry's `held`: which board, as its label names it, until when, by whom
    and why), or None; a registry from before holds has none. A Pi with two boards can be offered with one held."""
    hold = machine.get("held")
    if not isinstance(hold, dict):
        return None
    held = {key: _hold_field(key, hold.get(key)) for key in ("board", "until", "by", "why")}
    if not hold.get("board"):  # a site from before holds named the board
        held["board"] = "a board of it"
    return held


def _hold_field(key: str, value) -> str:
    """One field of a hold as the tools give it: a person wrote the board's label, the holder and the reason on the
    site, so they are wrapped as untrusted; `until` passes when it is a time."""
    if not value:
        return "?"
    text = str(value)[:200]
    return text if key == "until" and is_time(text) else wrap_untrusted(text)


async def _welland(sites: SiteClient, live: bool = False) -> list[Board]:
    machines, entry = await sites.welland_registry(live=live)
    boards = []
    for name, m in _chosen(machines).items():
        types = [_checked(b["type"], TYPES) for b in m.get("boards") or [] if isinstance(b, dict) and b.get("type")]
        network = m.get("network") or {}
        boot_id = network.get("boot_id") if network.get("current_boot") is True else None
        boards.append(
            _board(
                "welland",
                name,
                entry,
                type=", ".join(dict.fromkeys(types)) or None,
                condition=_checked(m.get("condition") or "unknown", CONDITIONS),
                offered=m.get("offered"),
                last_seen=_time(m.get("last_seen")),
                boot_id=_checked(boot_id, _UUID),
                setup_port=m.get("setup_port") is True,
                held=_held(m),
            )
        )
    return boards


async def _ps1(sites: SiteClient, live: bool = False) -> list[Board]:
    hosts, entry = await sites.ps1_hosts(live=live)
    return [_board("ps1", h, entry, condition="offered", offered=True) for h in hosts]


def _tt_type(status: dict) -> str | None:
    chip = (status.get("board") or {}).get("chip")
    if status.get("kind") == "fpga":
        return "FPGA board"
    if chip == "asic":
        return "chip board"
    return None


async def _tt_board(sites: SiteClient, slug: str, cat: Entry, live: bool = False) -> Board:
    try:
        status, entry = await sites.tt_status(slug, live=live)
    except SiteError:
        return _board("tinytapeout", slug, cat, condition="unknown")
    stale = cat.stale or entry.stale
    if status.get("reachable") is not True:
        return _board("tinytapeout", slug, entry, stale=stale, condition="not connected")
    return _board(
        "tinytapeout",
        slug,
        entry,
        stale=stale,
        type=_tt_type(status),
        condition="connected",
        usb_serial=_checked((status.get("board") or {}).get("usb_serial"), _HEX_ID),
    )


async def _tinytapeout(sites: SiteClient, live: bool = False) -> list[Board]:
    slugs, cat = await sites.tt_slugs(live=live)
    return list(await asyncio.gather(*(_tt_board(sites, s, cat, live) for s in slugs)))


async def fresh_board(sites: SiteClient, board: Board) -> Board | None:
    """`board` as its site says it is now, for the ops that decide by it (issue 39): a welland Pi from one live read
    of the registry (offered, condition, setup port, hold), a ps1 host from one live read of the host list (listed =
    offered); never a cached copy. None when the site no longer lists it; SiteError when the site cannot be read, so
    that nothing is decided from an older copy. A Tiny Tapeout board is returned as it is: nothing is decided from
    its listing (the ops read its board page and status.json live where they act on them)."""
    if board.site == "welland":
        boards = await _welland(sites, live=True)
    elif board.site == "ps1":
        boards = await _ps1(sites, live=True)
    else:
        return board
    return next((b for b in boards if b.id == board.id), None)


async def tt_serials_on(sites: SiteClient, name: str) -> list[str | None]:
    """The ids (USB serials) of the Tiny Tapeout boards (type "TT ...") the live welland registry puts on
    Pi `name`; [] when it carries none. An id is None when the Pi did not report one."""
    machines, _ = await sites.welland_registry(live=True)
    entry = _chosen(machines).get(name) or {}
    return [b.get("id") for b in entry.get("boards") or [] if isinstance(b, dict) and is_tt_type(b.get("type"))]


async def tt_board_with_serial(sites: SiteClient, serials: list[str | None], live: bool = False) -> Board | None:
    """The Tiny Tapeout site's board whose USB serial is one of `serials`, or None when the site lists
    none of them. SiteError when the catalogue, or the status of a board that could be the one, cannot
    be read: "not listed" must not be said of a board the site could not show."""
    boards = await _tinytapeout(sites, live)
    found = next((b for b in boards if b.usb_serial and b.usb_serial in serials), None)
    if found is None and any(b.condition == "unknown" for b in boards):
        raise SiteError("tinytapeout: could not read every board's status.json, so cannot tell which is on this Pi")
    return found


# --- Pis the site does not offer -------------------------------------------------------------------


def _why_not_unoffered(board: Board) -> str | None:
    """Why allow_unoffered cannot reach this board (short), or None when it can."""
    if board.site == "ps1":
        return "ps1 lists only the hosts it offers, so it cannot tell that another host is up"
    if board.site != "welland":
        return "a Tiny Tapeout board already reaches its Pi without it"
    if board.condition == "missing":
        return "not checking in"
    if board.condition not in UP:
        return f"condition {board.condition}"
    if board.setup_port:
        return "on the setup port"
    return None


def unoffered_refusal(board: Board) -> str | None:
    """Why `allow_unoffered` does not cover `board`, or None when it does: a welland Pi that is up and
    running (condition operational or attention) and not on the setup port (a Pi there is being set up)."""
    why = _why_not_unoffered(board)
    if why is None:
        return None
    if board.site != "welland":
        return f"allow_unoffered covers only welland Pis: {why}"
    if board.setup_port:
        return f"{board.id} is on the setup port (it is being set up): allow_unoffered does not cover it"
    if board.condition == "missing":
        state = "missing (not checking in)"
    else:
        state = f"in condition {board.condition}"
    return f"{board.id} is {state}: allow_unoffered reaches only a Pi that is up (condition operational or attention)"


def needs_option(board: Board, allow_unoffered: bool) -> bool:
    """A welland Pi the site does not offer, reached without allow_unoffered: nothing may ssh to it.

    Decided from the inventory, never from ssh: a master another claim left open must not let a
    claim without the option in. (A Tiny Tapeout board's Pi is reached through the board, whose site
    is tinytapeout, so this never applies to it.)"""
    return board.site == "welland" and board.offered is not True and not allow_unoffered


def hold_text(hold: dict | None) -> str:
    """ "acorn-willow 0x0054b48664b04854 is held for maintenance until 2026-12-13T01:15:00+00:00 by fo-acorn: fallback
    test", or "" for no hold."""
    return "{board} is held for maintenance until {until} by {by}: {why}".format(**hold) if hold else ""


def held_text(board: Board) -> str:
    """hold_text of a board's own hold ("" when no board of its Pi is held)."""
    return hold_text(board.held)


def hold_warning(hold: dict | None) -> str:
    """What a claim says, and why a power cycle stops, when a board of the Pi is held: a claim, a connection and a
    command reach the whole Pi, and a power cycle cuts every board on it. "" for no hold."""
    if not hold:
        return ""
    return (f"{hold_text(hold)}. It is on this Pi: connect and run reach it too, and a power cycle cuts its power. "
            "Leave it alone unless the user says it is theirs")


def not_offered(board: Board) -> str:
    """What to say when the page of a welland Pi is a 404 (the site does not offer it) and the option is off."""
    state = f"condition {board.condition}" + (f"; {held_text(board)}" if board.held else "")
    head = f"welland does not offer {board.id} ({state}); "
    why = _why_not_unoffered(board)
    if why is None:
        text = head + "if the user wants it anyway and it is up, pass allow_unoffered"
        if has_tt_board(board):
            text += "; or claim its Tiny Tapeout board instead, which reaches this Pi without the option"
        return text
    if board.setup_port:
        why = "it is on the setup port (being set up)"
    elif board.condition == "missing":
        why = "it is not checking in"
    else:
        why = "only a Pi that is up (condition operational or attention) can be reached"
    return head + f"allow_unoffered will not help: {why}"


def offered_note(board: Board) -> str:
    """The note on results for a Pi reached with allow_unoffered that the site does not offer."""
    note = OFFERED_NOTE.format(condition=board.condition)
    if board.held:
        note += f"; {held_text(board)}"
    if board.stale:
        note += " (the fleet registry could not be refreshed; this may be out of date)"
    return note


async def welland_entry(sites: SiteClient, name: str) -> dict | None:
    """The (cached) registry entry of welland Pi `name`, the one the inventory shows; None if not listed."""
    machines, _ = await sites.welland_registry()
    return _chosen(machines).get(name)


def _tests(tests: dict) -> dict:
    """A board's tests {name: result}: a check's name the site knows, with its result checked; any other name the Pi
    sent goes, with its result, into one wrapped "unchecked_fields"."""
    known = {k: _checked(v, RESULTS) for k, v in tests.items() if k in TESTS and isinstance(v, str)}
    other = {str(k): v for k, v in tests.items() if k not in TESTS and isinstance(v, str)}
    if other:
        known["unchecked_fields"] = wrap_untrusted(json.dumps(other, ensure_ascii=False))
    return known


def registry_facts(entry: dict) -> dict:
    """What board_status shows from a welland Pi's registry entry: "boot_check" {"result", "at"},
    "boards" [{"type", "id", "result", "tests"}] and "fleet_page" (the human page with the boot check history,
    the events of this boot and the kernel console). A key is left out when the entry lacks it. What the Pi
    reported is checked or wrapped (see CONDITIONS and the forms above it)."""
    facts: dict = {}
    check = entry.get("check")
    if isinstance(check, dict):
        facts["boot_check"] = {"result": _checked(check.get("result"), RESULTS), "at": _time(check.get("at"))}
    boards = []
    for b in entry.get("boards") or []:
        if not isinstance(b, dict):
            continue
        tests = b.get("tests")
        board = {
            "type": _checked(b.get("type"), TYPES),
            "id": _checked(b.get("id"), _HEX_ID),  # a board's own word (its DNA, its USB serial)
            "result": _checked(b.get("result"), RESULTS),
        }
        if isinstance(tests, dict):
            board["tests"] = _tests(tests)
        boards.append(board)
    if boards:
        facts["boards"] = boards
    serial = entry.get("serial")
    if isinstance(serial, str) and _SERIAL.fullmatch(serial):
        facts["fleet_page"] = FLEET_PAGE.format(serial=serial)
    return facts


def _watts(value) -> float | None:
    """A port's watts as a number, or None (a JSON true is not 1 W; "" and non-numbers are None)."""
    if isinstance(value, bool) or not isinstance(value, str | int | float) or value == "":
        return None
    try:
        watts = float(value)
    except ValueError:
        return None
    return watts if math.isfinite(watts) else None


def _on_port(machine, name: str, serial: str | None) -> bool:
    """Whether a machine of a switch port row is this Pi: by serial when the row gives one, else by hostname."""
    if not isinstance(machine, dict):
        return False
    if isinstance(machine.get("serial"), str):
        return serial is not None and machine["serial"] == serial
    return machine.get("hostname") == name


async def port_facts(sites: SiteClient, name: str, serial: str | None) -> dict | None:
    """Read-only facts of the switch port a welland Pi's name gives: {"link_up", "poe_state", "watts"}
    (a value the page does not give plainly is None). None when the page cannot be read, does not show
    that port, or shows another machine on it (`serial`: the Pi's registry serial). Nothing here ever
    acts on a switch."""
    sp = switch_port("welland", name)
    if sp is None:
        return None
    port, switch = sp
    try:
        switches, _ = await sites.welland_switches()
    except SiteError:
        return None
    for s in switches:
        if s.get("index") != switch:
            continue
        for p in s.get("ports") or []:
            if not (isinstance(p, dict) and p.get("port") == port):
                continue
            if not any(_on_port(m, name, serial) for m in p.get("machines") or []):
                return None
            link, poe = p.get("link_up"), p.get("poe_state")
            return {
                "link_up": link if isinstance(link, bool) else None,
                "poe_state": _checked(poe, POE_STATES) if isinstance(poe, str) else None,
                "watts": _watts(p.get("watts")),
            }
    return None


_LOADERS = {"welland": _welland, "ps1": _ps1, "tinytapeout": _tinytapeout}


async def inventory(sites: SiteClient, site: str | None = None, live: bool = False) -> Inventory:
    if site is not None and site not in SITES:
        raise ValueError(f"unknown site {shown_id(site)}; sites are {', '.join(SITES)}")
    wanted = [site] if site else list(SITES)
    results = await asyncio.gather(*(_LOADERS[s](sites, live) for s in wanted), return_exceptions=True)
    inv = Inventory()
    for s, result in zip(wanted, results, strict=True):
        if isinstance(result, SiteError):
            inv.notes[s] = f"unavailable: {wrap_untrusted(str(result))}; {NOTES[s]}"  # the site's words
        elif isinstance(result, BaseException):
            raise result
        else:
            inv.boards.extend(sorted(result, key=lambda b: b.name))
            inv.notes[s] = NOTES[s]
    return inv
