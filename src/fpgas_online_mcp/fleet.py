"""The fleet_details and switch_ports results: welland's fleet and switch pages, fitted to the tool limit.

Pure functions over what the site published (machine.json, registry.json, switches.json); the
broker op reads the site and calls these. Read-only: a switch port row keeps only the fields in
PORT_COLUMNS, so the page's action fields (PoE and link switching) never reach an agent.
"""

import ipaddress
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .untrusted import TIME as _TIME
from .untrusted import wrap_untrusted

LIMIT = 8192  # the tool output limit
DEFAULT_LIMIT = 20  # items per list section when the caller gives no limit
SECTIONS = (
    "machine",
    "boards",
    "network",
    "switch_port",
    "boot_checks",
    "labels",
    "registrations",
    "events",
    "console",
)
DEFAULT_SECTIONS = ("machine", "boards", "network", "switch_port")
# list sections: paged, newest first by this key (None: in the site's order)
PAGED = {"boards": None, "boot_checks": None, "registrations": "last_confirmed", "events": "ts", "console": "at"}
# Sections that are text the Pi sent (anyone can log in to a Pi and plant text): each is wrapped once.
UNTRUSTED = {"boards", "boot_checks", "registrations", "events", "console"}
UNTRUSTED_MACHINE = ("registered_model", "cameras")  # machine fields the Pi reports about itself: wrapped whole
FALLBACK_UNAVAILABLE = ("boot_checks", "labels", "registrations", "events", "console")
PORT_COLUMNS = [
    "switch",
    "port",
    "machines",
    "link_up",
    "speed",
    "poe_state",
    "watts",
    "vlan",
    "lldp_name",
    "lldp_port",
    "rx_errors",
    "tx_errors",
    "net_ok",
    "net_title",
    "badge_words",
    "empty",
    "unregistered",
]
# the rest the site says of a port, for an answer of one port: result key -> the row's key
PORT_DETAIL = {
    "role": "role",
    "unregistered_note": "unregistered_title",
    "poe": "poe_title",
    "link_enabled": "admin_enabled",
    "vlan": "vlan_title",
    "gateway_interface": "gw_title",
    "site_can_switch_power": "can_power",
    "boot": "boot",  # the last netboot file sent to the port, and for an unregistered device its last lease
}
MAX_MACS = 20  # in the detail: an uplink has every MAC of the fleet
MAX_DETAIL_TEXT = 400  # characters of one text in the detail: an uplink lists every VLAN
SWITCH_KEYS = ("index", "name", "model", "status", "read_at", "known_issues", "empty_ports")
PAGE_URL = "https://welland.fpgas.online/fleet/{serial}/"
NOT_REGISTERED = "no host with this serial has registered"  # machine.json's 404 for a serial it does not know


# --- what passes unwrapped -------------------------------------------------------------------------
# Everything else the site publishes reaches an agent wrapped as untrusted (guard): much of it is text a Pi
# sends, and anyone can log in to a Pi. A string passes unwrapped only when its key has a form below and the
# string has that form; one that does not is wrapped, not dropped. A field the site adds later is wrapped
# until a form is given here. Numbers, booleans and null carry no text and pass; so does "".
# FORMS hold anywhere, also deep in what a Pi sends, where a Pi chooses keys too (a lease's or a route's extra
# keys): so none of them can carry words. The forms of the site's own words (a switch's name, a known issue, a
# netboot file) hold only where the tools read those (SWITCH_FORMS, BOOT_FORMS). ASCII only: "\d" would take
# any script's digits.
_A = re.ASCII
_DIGITS = re.compile(r"\d{1,12}", _A)
_NUMBER = re.compile(r"\d{1,12}(\.\d{1,6})?", _A)
_SERIAL = re.compile(r"[0-9a-f]{8,16}", _A)
_HOST = re.compile(r"pi-sw\d{1,2}-p\d{1,2}|pi\d{1,3}", _A)  # welland's and ps1's host names
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", _A)
_MAC = re.compile(r"[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}", _A)
# a Pi's page on its site, or its board page: "/fleet/<serial>/", "/fpgas/pi-sw1-p2.html"
_PAGE = re.compile(
    r"https://(welland|ps1|tinytapeout)\.fpgas\.online/(fleet/[0-9a-f]{8,16}/|fpgas/(pi-sw\d{1,2}-p\d{1,2}|pi\d{1,3})\.html)",
    _A,
)
_SWITCH_PORT = re.compile(r"sw\d{1,2} p\d{1,2}", _A)  # machine.port, "sw1 p2"
_SPEED = re.compile(r"\d{1,6}[KMG]?", _A)
_COMMIT = re.compile(r"[0-9a-f]{7,40}", _A)
_REPOS = "poe|site|infra|mcp|docs|tt|setup-pi|test-designs"
_ISSUE = re.compile(rf"({_REPOS}) #\d{{1,6}}", _A)  # a known issue's name, "poe #16"
_ISSUE_URL = re.compile(rf"https://github\.com/fpgas-online/fpgas\.online-({_REPOS})/issues/\d{{1,6}}", _A)
_SWITCH_NAME = re.compile(r"sw-[a-z]{2,12}-[a-z0-9]{2,12}-[a-z0-9]{1,4}", _A)  # "sw-netgear-gsm7252ps-s2"
_SWITCH_MODEL = re.compile(r"[a-z]{2,4}[0-9]{2,6}[a-z]{0,3}", _A)  # "gsm7252ps"
_BOARD_ID = re.compile(  # "welland:pi-sw1-p2", "ps1:pi3", "tinytapeout:tt-ab2a48a7ee008dd9"
    r"welland:pi-sw\d{1,2}-p\d{1,2}|ps1:pi\d{1,3}|tinytapeout:(tt-[0-9a-f]{16}|fpga-\d{1,3}|tt\d{2})", _A
)
_FILE = re.compile(r"[A-Za-z0-9_-]{1,24}(\.[A-Za-z0-9]{1,8})?", _A)  # a netboot file, "kernel8.img"


def shown_id(name: object) -> str:
    """A board's name for the tools' own words: as it is when it has the form of one, else wrapped."""
    text = str(name)
    return text if _BOARD_ID.fullmatch(text) else wrap_untrusted(text)


def _is(pattern: re.Pattern) -> Callable[[str], bool]:
    return lambda s: pattern.fullmatch(s) is not None


def _one_of(*words: str) -> Callable[[str], bool]:
    return lambda s: s in words


def _is_ip(s: str) -> bool:
    if "%" in s:  # an IPv6 scope id is any text after the "%": ipaddress accepts "fe80::1%any words"
        return False
    try:
        ipaddress.ip_address(s)
    except ValueError:
        return False
    return True


def _host_or_serial(s: str) -> bool:
    return _HOST.fullmatch(s) is not None or _SERIAL.fullmatch(s) is not None


_TIMES = (
    "generated_at", "as_of", "first_seen", "last_seen", "checked", "changed", "recorded", "last_ack", "expires",
    "acked_at", "since", "receiving_since", "port_seen_at", "until", "at", "ts", "read_at", "lease_at", "netboot_at",
    "leased_at", "built",
)  # fmt: skip
FORMS: dict[str, Callable[[str], bool]] = {
    **{k: _is(_TIME) for k in _TIMES},
    "serial": _is(_SERIAL),
    "hostname": _is(_HOST),
    "host": _host_or_serial,
    "machines": _host_or_serial,  # a switch row's machines, by host name else serial
    "boot_id": _is(_UUID),
    "mac": _is(_MAC),
    "macs": _is(_MAC),
    "address": _is_ip,
    "gateway": _is_ip,
    "server": _is_ip,
    "page": _is(_PAGE),
    "board_page": _is(_PAGE),
    "port": lambda s: _DIGITS.fullmatch(s) is not None or _SWITCH_PORT.fullmatch(s) is not None,
    "verified_port": _is(_DIGITS),
    "condition": _one_of("operational", "attention", "missing", "checking"),  # site views/fpgas.py CONDITION_KEYS
    "check": _one_of("pass", "fail", "error", "missing", "verifying"),
    "state": _one_of(  # systemd-networkd's operational states
        "missing", "off", "no-carrier", "dormant", "degraded-carrier", "carrier", "degraded", "enslaved", "routable"
    ),
    "administrative_state": _one_of(
        "pending", "initialized", "configuring", "configured", "unmanaged", "failed", "linger"
    ),
    "family": _one_of("ipv4", "ipv6"),
    "scope": _one_of("global", "link", "host", "site", "nowhere"),
    "poe_state": _one_of("delivering", "searching", "fault", "disabled"),
    "speed": _is(_SPEED),
    "vlan": _is(_DIGITS),
    "watts": _is(_NUMBER),
    "rx_errors": _is(_DIGITS),
    "tx_errors": _is(_DIGITS),
    "commit": _is(_COMMIT),
}
# a switch's summary in switches.json, which the site writes from its own settings
SWITCH_FORMS = FORMS | {
    "issue": _is(_ISSUE),
    "url": _is(_ISSUE_URL),
    "name": _is(_SWITCH_NAME),
    "model": _is(_SWITCH_MODEL),
    "status": _one_of("answering", "not answering"),  # site views/switches.py _status
}
# a port's boot record, which the gateway writes of the files it sent from its own folder
BOOT_FORMS = FORMS | {"netboot_file": _is(_FILE)}

# The keys of the site's machine.json, registry.json and switches.json that the tools pass on, and the tools' own
# (site views/machine.py, views/switches.py, rootbuild.py, network.py at site main 4da018b). A key not here is a
# name the site added later or one a Pi chose (the extra keys of a lease or a route): it and its value go,
# wrapped together, into "unchecked_fields", so no such name reaches an agent unwrapped.
KNOWN_KEYS = frozenset(SWITCH_FORMS | BOOT_FORMS) | frozenset(PORT_COLUMNS + list(PORT_DETAIL) + list(SWITCH_KEYS)) | {
    # machine
    "label", "model_full", "registered_model", "memory", "port_note", "condition_reason", "offered",
    "offered_reason", "held", "by", "why", "board", "online", "uptime_s", "start", "reason", "rsts", "setup_port",
    "cameras", "site_power_cycle", "result", "root", "image", "error",
    # network
    "interface", "last_ack_source", "current_boot", "addresses", "prefixlen", "valid_lifetime_s",
    "preferred_lifetime_s", "default_routes", "metric", "protocol", "lease", "lifetime_s",
    # labels
    "missing", "field", "sent_by", "sent_by_title", "unread", "notes", "refusals", "kind", "text", "images", "title",
    "png", "pdf", "label_input",
    # console, beside its lines
    "count", "partial", "receiver_late", "not_set_up",
    # the tools' own: a port's detail, its boot record, a switch's summary
    "macs_total", "lease_ago", "netboot_file", "kernel_sent", "words",
}  # fmt: skip
UNCHECKED = "unchecked_fields"


def guard(
    value: Any, key: str | None = None, whole: tuple[str, ...] = (), forms: dict[str, Callable[[str], bool]] = FORMS
) -> Any:
    """value as an agent may see it: every string wrapped as untrusted unless its key's form (in `forms`) holds.

    Lists take their key's form for each item; a dict is guarded key by key, its keys not in KNOWN_KEYS wrapped
    together with their values under UNCHECKED; a key in `whole` is wrapped whole whatever it holds."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        form = forms.get(key or "")
        return value if value == "" or (form is not None and form(value)) else wrap_untrusted(value)
    if isinstance(value, list):
        return [guard(v, key, forms=forms) for v in value]
    if isinstance(value, dict):
        out = {
            k: wrap_untrusted(v if isinstance(v, str) else _compact(v))
            if k in whole and v is not None
            else guard(v, k, forms=forms)
            for k, v in value.items()
            if k in KNOWN_KEYS
        }
        unknown = {str(k): v for k, v in value.items() if k not in KNOWN_KEYS}
        if unknown:
            out[UNCHECKED] = wrap_untrusted(_compact(unknown))
        return out
    return wrap_untrusted(_compact(value))


def _compact(obj) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


def _size(obj) -> int:
    return len(_compact(obj).encode())


def parse_sections(value: Any) -> list[str]:
    """The sections asked for: None the defaults, "all" (alone or in a list) every one."""
    if value is None:
        return list(DEFAULT_SECTIONS)
    names = [value] if isinstance(value, str) else value
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        raise ValueError("sections must be a list of section names")
    names = [n.strip() for n in names]
    if "all" in names:
        return list(SECTIONS)
    unknown = [n for n in names if n not in SECTIONS]
    if unknown:
        raise ValueError(f"unknown section(s) {', '.join(unknown)}; sections are {', '.join(SECTIONS)} or all")
    return list(dict.fromkeys(names))


def hostnames(machines: list[dict]) -> dict[str, str]:
    """serial -> hostname for every registry entry (switch rows name machines by serial only)."""
    return {
        m["serial"]: m["hostname"]
        for m in machines
        if isinstance(m.get("serial"), str) and isinstance(m.get("hostname"), str)
    }


def port_view(row: dict, names: dict[str, str], switch: int | None = None) -> dict:
    """A switch port row cut to PORT_COLUMNS; machines by host name (else serial)."""
    view: dict = {} if switch is None else {"switch": switch}
    for key in PORT_COLUMNS[1:]:
        if key not in row:
            continue
        value = row[key]
        if key == "machines":
            value = [names.get(m.get("serial"), m.get("serial")) if isinstance(m, dict) else m for m in value or []]
        view[key] = value
    if "unregistered" in view:  # the page's mark, "?" or ""
        view["unregistered"] = bool(view["unregistered"])
    return guard(view)


def port_detail(row: dict, names: dict[str, str]) -> dict:
    """What the site says of one port beyond its columns, with each machine's condition and last DHCP lease."""
    detail: dict = {}
    for key, source in PORT_DETAIL.items():
        value = row.get(source)
        if isinstance(value, str) and len(value) > MAX_DETAIL_TEXT:
            value = value[:MAX_DETAIL_TEXT] + " ... (cut)"
        detail[key] = value
    macs = row.get("macs") or []
    detail["macs"] = macs[:MAX_MACS]
    if len(macs) > MAX_MACS:
        detail["macs_total"] = len(macs)
    detail["machines"] = [
        {
            "host": names.get(m.get("serial"), m.get("serial")),
            "label": str(m["label"]) if m.get("label") else None,  # has the model the Pi reports
            "condition": m.get("condition"),
            "lease_at": m.get("lease_at") or None,
            "lease_ago": m.get("lease_ago") or None,
            "setup_port": m.get("setup_port"),
        }
        for m in row.get("machines") or []
        if isinstance(m, dict)
    ]
    return guard(detail, forms=BOOT_FORMS)


def find_port(switches: list[dict], serial: str | None, hostname: str | None) -> tuple[int | None, dict] | None:
    """(switch index, row) of the port a machine is on: the row listing its serial, else the row whose
    LLDP name is the host name; None when no row has it."""
    by_name = None
    for s in switches:
        for row in s.get("ports") or []:
            if not isinstance(row, dict):
                continue
            serials = {m.get("serial") for m in row.get("machines") or [] if isinstance(m, dict)}
            if serial and serial in serials:
                return s.get("index"), row
            if by_name is None and hostname and row.get("lldp_name") == hostname:
                by_name = (s.get("index"), row)
    return by_name


def fallback(entry: dict, port: tuple[int | None, dict] | None, port_error: str | None = None) -> dict:
    """A machine.json-shaped dict from the registry entry and its switch port, for a site without
    machine.json (it answers 404). The sections only machine.json has are listed as unavailable."""
    serial = entry.get("serial")
    data = {
        "serial": serial,
        "page": PAGE_URL.format(serial=serial),
        "machine": {k: v for k, v in entry.items() if k not in ("boards", "network")},
        "boards": entry.get("boards") or [],
        "network": entry.get("network"),
        "switch_port": None,
        "unavailable": list(FALLBACK_UNAVAILABLE),
    }
    if port is not None:
        data["switch_port"] = port[1]
        data["switch_index"] = port[0]
    else:
        data["switch_port_error"] = port_error or "no switch port lists this Pi now"
    return data


CLIP_START = 1024  # a string longer than this is the first cut when one item is too big
CLIP_MIN = 64  # below this a section is left out instead
_OPEN, _CLOSE = wrap_untrusted("").split("</", 1)[0], "</board-output>"


def _clip(obj: Any, cap: int, page: str) -> Any:
    """obj with every string longer than cap bytes cut to cap, marked with how much and where the rest is.
    A wrapped (untrusted) string keeps its wrapper whole."""
    if isinstance(obj, dict):
        return {k: _clip(v, cap, page) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_clip(v, cap, page) for v in obj]
    if not isinstance(obj, str):
        return obj
    wrapped = obj.startswith(_OPEN) and obj.endswith(_CLOSE)
    inner = obj[len(_OPEN) : -len(_CLOSE)] if wrapped else obj
    data = inner.encode()
    mark = f"[\u2026 {len(data) - cap} bytes cut; full text on the page {page}]"
    if len(data) <= cap + len(mark.encode()):
        return obj
    inner = data[:cap].decode(errors="ignore") + mark
    return f"{_OPEN}{inner}{_CLOSE}" if wrapped else inner


@dataclass
class _Section:
    name: str
    value: Any
    total: int = 0
    offset: int = 0
    shown: int = 0
    asked: int = 0  # how many the caller asked for (shown before any cut)
    extra: dict | None = None  # console: its other fields
    dropped: bool = False
    cap: int | None = None  # strings are cut to this many bytes (an item too big for the limit)
    page: str = ""

    @property
    def paged(self) -> bool:
        return self.name in PAGED and isinstance(self.value, list)

    def items(self) -> list:
        items = self.value[: self.shown]
        return items if self.cap is None else [_clip(i, self.cap, self.page) for i in items]

    def largest_item(self) -> int:
        return max((_size(i) for i in self.value[: self.shown]), default=0)

    def render(self) -> Any:
        if not self.paged:
            return self.value if self.cap is None else _clip(self.value, self.cap, self.page)
        items = self.items()
        if self.name in UNTRUSTED:
            items = wrap_untrusted("\n".join(_compact(i) for i in items)) if items else []
        if self.extra is not None:
            return {**self.extra, "lines": items}
        return items


def _newest_first(items: list, key: str | None) -> list:
    if key is None:
        return list(items)
    return sorted(items, key=lambda i: str(i.get(key) or "") if isinstance(i, dict) else "", reverse=True)


def _section(name: str, data: dict, names: dict[str, str], offset: int, limit: int) -> _Section:
    value = data.get(name)
    extra = None
    if name == "machine":
        value = guard(value, whole=UNTRUSTED_MACHINE)
    elif name == "network" and value is None and data.get("network_error"):
        value = guard({"error": data["network_error"]})
    elif name in ("network", "labels"):
        value = guard(value)
    elif name == "switch_port" and isinstance(value, dict):
        value = port_view(value, names, data.get("switch_index"))
    elif name == "switch_port" and value is None and data.get("switch_port_error"):
        value = guard({"error": data["switch_port_error"]})
    elif name == "switch_port":
        value = guard(value)
    elif name == "console":
        if isinstance(value, dict):
            extra = guard({k: v for k, v in value.items() if k != "lines"})
            value = value.get("lines") or []
        else:
            value = (
                guard({k: data[f"console_{k}"] for k in ("error", "not_set_up") if data.get(f"console_{k}")}) or None
            )
    if name in PAGED and isinstance(value, list):
        items = _newest_first(value, PAGED[name])
        shown = max(0, min(limit, len(items) - offset))
        return _Section(name, items[offset:], len(items), offset, shown, shown, extra)
    return _Section(name, value)


def _safe_page(page: Any, serial: Any) -> str:
    """The page to name in the tool's own words: the site's, if it has the form of a page of ours, else the one
    the serial gives, else the fleet list."""
    if isinstance(page, str) and _PAGE.fullmatch(page):
        return page
    if isinstance(serial, str) and _SERIAL.fullmatch(serial):
        return PAGE_URL.format(serial=serial)
    return PAGE_URL.format(serial="").rstrip("/") + "/"


def details(
    data: dict,
    sections: list[str],
    names: dict[str, str],
    offset: int = 0,
    limit: int | None = None,
    head: dict | None = None,
) -> dict:
    """The fleet_details result for these sections, at most LIMIT bytes.

    List sections are paged (newest first) with `paging` saying how many there are and the next
    offset. Too long: the longest section is cut first (a list to fewer items; text longer than the
    rest allows cut, marked, with the page for the full text; left out only when that is not enough),
    and `cut` says what was cut and how to get it. `head` goes first (the board, its Pi, as_of).
    """
    limit = DEFAULT_LIMIT if limit is None else limit
    serial = data.get("serial")
    head = {**(head or {}), **guard({"serial": serial, "page": data.get("page") or PAGE_URL.format(serial=serial)})}
    page = _safe_page(data.get("page"), serial)  # the tool's own notes name it unwrapped
    if data.get("generated_at"):
        head["as_of"] = guard(data["generated_at"], "as_of")
    unavailable = [s for s in sections if s in (data.get("unavailable") or [])]
    secs = [_section(n, data, names, offset, limit) for n in sections if n not in unavailable]
    for s in secs:
        s.page = page

    def build() -> dict:
        result = dict(head)
        paging = {}
        for s in secs:
            if s.dropped:
                continue
            result[s.name] = s.render()
            if s.paged:
                paging[s.name] = {"total": s.total, "offset": s.offset, "shown": s.shown}
                if s.offset + s.shown < s.total:
                    paging[s.name]["next"] = s.offset + s.shown
        if paging:
            result["paging"] = paging
        cut = {}
        for s in secs:
            if s.dropped:
                cut[s.name] = (
                    f"left out to fit {LIMIT // 1024} KB; call fleet_details with sections=['{s.name}'] alone, "
                    f"or see the page {page}"
                )
            else:
                notes = []
                if s.cap is not None:
                    notes.append(
                        f"long text cut to {s.cap} bytes per field to fit {LIMIT // 1024} KB; the full text is on "
                        f"the page {page}"
                    )
                if s.paged and s.shown < s.asked:
                    notes.append(
                        f"{s.shown} of {s.total} shown to fit {LIMIT // 1024} KB; for more call fleet_details with "
                        f"sections=['{s.name}'], offset={s.offset + s.shown}, limit={max(1, s.shown)}"
                    )
                if notes:
                    cut[s.name] = "; ".join(notes)
        if cut:
            result["cut"] = cut
        if unavailable:
            result["unavailable"] = unavailable
        if data.get("unavailable"):
            result["note"] = (
                f"welland does not publish /fleet/{serial}/machine.json yet: these are the registry entry and its "
                f"switch port row. The full details (boot checks, labels, registrations, events, console) need "
                f"the newer site; the page shows them: {page}"
            )
        return result

    while _size(build()) > LIMIT:
        live = [s for s in secs if not s.dropped]
        if not live:
            break
        biggest = max(live, key=lambda s: _size(s.render()))
        if biggest.paged and biggest.cap is None and biggest.largest_item() > LIMIT // 4:
            biggest.cap = CLIP_START  # one item alone would crowd out the rest: cut its long text first
        elif biggest.paged and biggest.shown > 1:
            _shrink(biggest, build)
        elif biggest.cap is None or biggest.cap > CLIP_MIN:
            biggest.cap = CLIP_START if biggest.cap is None else biggest.cap // 2
        else:
            biggest.dropped = True
    return build()


def _shrink(section: _Section, build) -> None:
    """Show as many items of section as fit (binary search); if even one does not, halve it."""
    lo, hi, full = 1, section.shown - 1, section.shown
    best = None
    while lo <= hi:
        mid = (lo + hi) // 2
        section.shown = mid
        if _size(build()) <= LIMIT:
            best, lo = mid, mid + 1
        else:
            hi = mid - 1
    section.shown = best if best is not None else max(1, full // 2)


# --- switch_ports ---------------------------------------------------------------------------------


def _counted(value: Any) -> bool:
    """An error counter that is not zero (the site gives counters as strings; '' is unknown)."""
    text = str(value if value is not None else "").strip()
    return text not in ("", "0")


def _problem(row: dict) -> bool:
    return row.get("net_ok") is False or _counted(row.get("rx_errors")) or _counted(row.get("tx_errors"))


def _switch_matches(s: dict, switch: int | str | None) -> bool:
    if switch is None:
        return True
    return s.get("index") == switch or (isinstance(switch, str) and s.get("name") == switch)


def switch_ports(
    switches: list[dict],
    names: dict[str, str],
    *,
    switch: int | str | None = None,
    port: int | None = None,
    board: tuple[str | None, str] | None = None,
    problems: bool = False,
    unregistered: bool = False,
    offset: int = 0,
    limit: int | None = None,
    head: dict | None = None,
) -> dict:
    """Every switch (summary) and its ports (compact rows in PORT_COLUMNS order), filtered, paged and
    at most LIMIT bytes. board is (serial, hostname). LookupError when the switch or board is not found."""
    chosen = [s for s in switches if _switch_matches(s, switch)]
    if not chosen:
        names = [(guard(s.get("index")), guard(s.get("name"), "name", forms=SWITCH_FORMS)) for s in switches]
        known = ", ".join(f"{index} ({name})" for index, name in names)
        raise LookupError(f"no switch {switch}; the switches are {known}")
    target = None
    if board is not None:
        target = find_port(chosen, *board)
        if target is None:
            raise LookupError(f"no switch port lists {guard(board[1], 'hostname')} now")
    rows, used, shown = [], [], []
    for s in chosen:
        mine = []
        for row in s.get("ports") or []:
            if not isinstance(row, dict):
                continue
            if port is not None and row.get("port") != port:
                continue
            if target is not None and (s.get("index"), row) != target:
                continue
            if problems and not _problem(row):
                continue
            if unregistered and not row.get("unregistered"):
                continue
            shown.append(row)
            view = port_view(row, names, s.get("index"))
            mine.append([view.get(c) for c in PORT_COLUMNS])
        rows += mine
        if mine or (target is None and port is None and not problems and not unregistered):
            used.append(guard({k: s.get(k) for k in SWITCH_KEYS}, forms=SWITCH_FORMS))
    if not used:
        used = [guard({k: s.get(k) for k in SWITCH_KEYS}, forms=SWITCH_FORMS) for s in chosen]
    rest = rows[offset:]
    asked = len(rest) if limit is None else min(limit, len(rest))
    level = 0  # how far the switch summaries are shortened (_summaries)

    def build(n: int) -> dict:
        result = {
            "site": "welland",
            **(head or {}),
            "switches": _summaries(used, level),
            "columns": PORT_COLUMNS,
            "ports": rest[:n],
            "total": len(rows),
            "offset": offset,
        }
        if len(shown) == 1 and n == 1:
            result["detail"] = port_detail(shown[0], names)
        if offset + n < len(rows):
            result["next"] = offset + n
        if n < asked:
            result["more"] = (
                f"{n} of {len(rest)} ports shown to fit {LIMIT // 1024} KB; for more call switch_ports again with "
                f"offset={offset + n}, or filter by switch, port, board or problems"
            )
        if level:
            result["note"] = (
                "the switches' known issues are shortened to fit; switch_ports with switch=<index> and port=<n> "
                "has room for them, and https://welland.fpgas.online/management/switches/ shows them"
            )
        return result

    # The summaries alone must leave room for at least one port (else `more` would repeat this offset).
    while level < len(_SUMMARY_LEVELS) - 1 and _size(build(min(1, asked))) > LIMIT:
        level += 1
    lo, hi = 0, asked
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _size(build(mid)) <= LIMIT:
            lo = mid
        else:
            hi = mid - 1
    return build(max(lo, min(1, asked)))  # never 0 of a non-empty page: the front end's backstop cuts text


_SUMMARY_LEVELS = ("full", "issue links", "issue count", "index and name")


def _summaries(used: list[dict], level: int) -> list[dict]:
    """The switch summaries, shortened: known_issues to issue/url, then to a count, then index and name only."""
    if level == 0:
        return used
    if level == 3:
        return [{"index": s.get("index"), "name": s.get("name")} for s in used]
    out = []
    for s in used:
        issues = s.get("known_issues") or []
        if level == 1:
            short = [{"issue": i.get("issue"), "url": i.get("url")} if isinstance(i, dict) else i for i in issues]
        else:
            short = len(issues)
        out.append({**s, "known_issues": short})
    return out
