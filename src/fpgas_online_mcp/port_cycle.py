"""Power-cycle a welland switch port that no live board holds, and report what happens on it.

power_cycle needs a board: one that is registered, that can be claimed, whose boot can be read. A device
that hung before it got an address has none of that; it has only its port. The site switches every access
port, so this sends the same /snmp/toggle (off and on again, done by the site, so the port cannot be left
off by a caller that dies) after checks that stand in for the in-use check:

- a port of a live (not missing) or offered board is refused: claim the board and use power_cycle;
- a port of a claimed board is refused;
- a trunk or uplink, a port without PoE, and a port whose PoE is switched off are refused (somebody
  switched it off; a cycle would leave it on);
- readings the site could not refresh (the switch does not answer it), and rows without the fields
  these checks need, are refused: what is not known is not taken as safe;
- a device that nobody knows but that works (a link, a MAC) or whose link is disabled at the switch, a Pi
  on the setup port, and a port that powers nothing need `override_reason`.

The site calls a Pi `missing` after 6 hours without a word from it, so a registered Pi that hung an hour
ago still holds its port: it goes through claim_board and power_cycle.

Afterwards the port is watched until a board checks in on it or the time is up. Nothing checking in is a
result, not a failure: the timeline says how far the device got.
"""

import asyncio
import time
from collections.abc import Callable
from datetime import datetime

from .fleet import BOOT_FORMS, SWITCH_FORMS, guard
from .sites import SiteError
from .untrusted import wrap_untrusted

POLL_S = 10.0
DEFAULT_WATCH_S = 180
MAX_WATCH_S = 600
MAX_ERROR_LEN = 300
MAX_AGE_S = 60  # the site hands out an older reading, marked as answering, while it makes a new one
FRESH_TRIES = 4
FRESH_WAIT_S = 5.0
# The site's answer for the port. Where the switch service's owed-on finisher runs, the toggle answers once the
# switch took the off and switches the port on after its off time (fpgas.online-poe snmp_switch/views.py _cycle).
TOGGLE_ANSWERS = {
    ("off", "on"): "switched off and on",
    ("off", "pending"): "switched off; the site switches it on after its off time",
}
# without one of these in the row, the port's state is not known
NEEDED = ("role", "can_power", "poe_action", "poe_state", "link_up", "admin_enabled", "macs", "machines")


class PortRefused(Exception):
    """The port was not cycled; the message says why and what to do instead."""


class OldReading(PortRefused):
    """The site's reading of the switch is too old to act on; it is probably making a new one now."""


def wall_s() -> float:
    return time.time()


def host_name(switch: int, port: int) -> str:
    return f"pi-sw{switch}-p{port}"


def find_row(switches: list[dict], switch: int, port: int) -> dict:
    """The row of this port on welland's switch page. PortRefused when there is none."""
    chosen = next((s for s in switches if s.get("index") == switch), None)
    if chosen is None:
        known = ", ".join(str(guard(s.get("index"))) for s in switches)
        raise PortRefused(f"welland has no switch {switch}; the switches are {known}")
    if chosen.get("reachable") is not True:
        raise PortRefused(
            f"the site's readings of switch {switch} are old "
            f"({guard(chosen.get('status'), 'status', forms=SWITCH_FORMS) or 'no status'}), "
            "so the port's "
            "state is not known"
        )
    read = chosen.get("read_from_ms")
    age = wall_s() - read / 1000 if isinstance(read, int | float) else None
    if age is None or abs(age) > MAX_AGE_S:
        how_old = "has no time" if age is None else f"is {age:.0f} s old by this machine's clock"
        raise OldReading(
            f"the site's reading of switch {switch} {how_old}, so the port's state is not known; check this "
            "machine's clock, and try again in a minute"
        )
    row = next((r for r in chosen.get("ports") or [] if isinstance(r, dict) and r.get("port") == port), None)
    if row is None:
        raise PortRefused(f"switch {switch} has no port {port}")
    absent = [key for key in NEEDED if key not in row]
    if absent:
        raise PortRefused(f"the site says nothing of {', '.join(absent)} of switch {switch} port {port}")
    return row


def on_port(machines: list[dict], row: dict, switch: int, port: int) -> list[dict]:
    """The registry entries of every Pi on this port: those the switch page lists on it, and those whose
    host name is the port's."""
    serials = {m.get("serial") for m in row.get("machines") or [] if isinstance(m, dict)}
    name = host_name(switch, port)
    return [m for m in machines if m.get("hostname") == name or (m.get("serial") and m["serial"] in serials)]


def port_state(row: dict) -> dict:
    return {
        "poe_state": guard(row.get("poe_state"), "poe_state") or "unknown",
        "watts": guard(row.get("watts"), "watts") or None,
        "link": guard(row.get("badge_words"), "badge_words") or ("link up" if row.get("link_up") else "no link"),
    }


def boot_records(row: dict) -> dict:
    """The site's records of the port's boot, those it has: {"leased_at"} (an unregistered device's last lease, None
    when the site knows of none) and/or {"netboot_at", "netboot_file", "kernel_sent"}.

    The file's name is no text of the device: the gateway records only files it has sent from its own tftp folder,
    and of those only the main boot files. It passes as it is when it has the form of a file name, else wrapped."""
    boot = row.get("boot")
    if not isinstance(boot, dict):
        return {}
    records = {}
    if "leased_at" in boot and (boot["leased_at"] is None or _time(boot["leased_at"])):
        records["leased_at"] = boot["leased_at"]
    if _time(boot.get("netboot_at")) and isinstance(boot.get("netboot_file"), str):
        file = guard(boot["netboot_file"], "netboot_file", forms=BOOT_FORMS)
        records |= {"netboot_at": boot["netboot_at"], "netboot_file": file}
        records["kernel_sent"] = boot.get("kernel_sent") is True
    return records


def _time(value) -> datetime | None:
    try:
        at = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return at if at.tzinfo else None


def boot_since(records: dict, before: dict) -> dict:
    """The records of `records` that are not those of `before`. A lease is new only if `before` says what was there:
    the site leaves `leased_at` out while the port has neither a link nor power."""
    new = {}
    if records.get("leased_at") and "leased_at" in before and records["leased_at"] != before["leased_at"]:
        new["leased_at"] = records["leased_at"]
    if records.get("netboot_at") != before.get("netboot_at"):
        new |= {k: v for k, v in records.items() if k != "leased_at"}
    return new


def boot_words(new: dict, row: dict, before: dict) -> str:
    """What the records since the cycle say; `row` and `before` tell what the site would have recorded."""
    if "netboot_at" in new:
        kernel = "a kernel was sent" if new["kernel_sent"] else "no kernel"
        words = f"the last netboot file sent since the cycle was {new['netboot_file']} ({kernel})"
        if "leased_at" in new and _time(new["leased_at"]) > _time(new["netboot_at"]):
            words += ", and an address was leased after that"
        return words
    if "leased_at" in new:
        return "an address was leased, and no netboot file is on record since the cycle"
    if "boot" not in row:
        return "the site does not say how far the boot got"
    if (leased := boot_records(row).get("leased_at")) and "leased_at" not in before:
        return (
            "no netboot file is on record since the cycle, and whether the last DHCP lease "
            f"({leased}) is from before it is not known"
        )
    if isinstance(row["boot"], dict) and "leased_at" in row["boot"]:
        return "no DHCP lease and no netboot file is on record since the cycle"
    return (
        "no netboot file is on record since the cycle"  # of a registered device's lease the port's records say nothing
    )


def check(row: dict, machines: list[dict], switch: int, port: int, override_reason: str | None) -> list[str]:
    """What was looked at before the cycle; PortRefused when it must not happen."""
    where = f"switch {switch} port {port}"
    if row.get("role"):
        raise PortRefused(f"not cycling {where}: it is not a board port ({guard(row['role'], 'role')})")
    if row.get("can_power") is not True:
        title = guard(row.get("power_title"), "power_title") or "-"
        raise PortRefused(f"not cycling {where}: the site does not switch this port ({title})")
    state = row.get("poe_state")
    if row.get("poe_action") == "on" or state == "disabled":
        raise PortRefused(
            f"not cycling {where}: its PoE is switched off, so somebody turned it off on purpose, and a cycle would "
            "leave it on; ask the user"
        )
    here = on_port(machines, row, switch, port)
    live = [m for m in here if m.get("condition") != "missing" or m.get("offered") is True]
    for m in live:
        if m.get("setup_port") is not True:
            raise PortRefused(
                f"not cycling {where}: welland:{guard(m.get('hostname'), 'hostname')} is on it (condition "
                f"{guard(m.get('condition'), 'condition')}). Claim "
                "that board and use power_cycle, which checks that nobody is using it (if it is hung, its claim "
                "needs override_reason; if the site does not offer it, also allow_unoffered). The site calls a Pi "
                "missing after 6 hours of silence"
            )
    doubts = []
    if any(m.get("setup_port") is True for m in here):
        doubts.append("a Pi on the setup port is on it, which somebody may be setting up")
    elif row.get("link_up") or row.get("macs"):
        link = guard(row.get("badge_words"), "badge_words") or "link up"
        doubts.append(
            f"a device that never registered has a link on it ({link}), so it may be "
            "working"
        )
    if row.get("admin_enabled") is not True:
        doubts.append("its link is disabled at the switch, so a working device would show no link either")
    if state != "delivering" and state != "fault":
        shown = guard(state, "poe_state") or "unknown"
        doubts.append(f"it powers nothing (PoE {shown}), so a cycle is unlikely to help")
    if doubts and not override_reason:
        raise PortRefused(
            f"not cycling {where}: {'; '.join(doubts)}. Only if the user says it is fine, call again with "
            "override_reason saying why"
        )
    missing = ", ".join(str(guard(m.get("hostname"), "hostname")) for m in here if m.get("condition") == "missing")
    steps = [] if live else [f"no live board on it{f' ({missing} was here and is missing)' if missing else ''}"]
    steps += [f"going ahead on override_reason although {d}" for d in doubts]
    return steps


async def _read(sites, switch: int, port: int) -> tuple[dict, list[dict]]:
    switches, _ = await sites.welland_switches(live=True)
    machines, _ = await sites.welland_registry(live=True)
    return find_row(switches, switch, port), machines


def _boot(machine: dict) -> str | None:
    network = machine.get("network") or {}
    return network.get("boot_id") if network.get("current_boot") is True else None


def _by_serial(machines: list[dict]) -> dict[str, dict]:
    return {str(m.get("serial")): m for m in machines}


async def cycle_port(
    switch: int,
    port: int,
    sites,
    override_reason: str | None = None,
    watch_s: int = DEFAULT_WATCH_S,
    should_stop: Callable[[], str | None] = lambda: None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], object] = asyncio.sleep,
) -> dict:
    """Cycle the port and watch it. PortRefused or SiteError when nothing was sent to the switch.

    `should_stop()` is asked just before the toggle: a reason ends it with nothing toggled.
    `ok` is whether the switch was cycled; `checked_in` the board that then checked in, or None."""
    for left in reversed(range(FRESH_TRIES)):
        try:
            row, machines = await _read(sites, switch, port)
            break
        except OldReading:  # asking made the site read the switch again
            if not left:
                raise
            await sleep(FRESH_WAIT_S)
    steps = check(row, machines, switch, port, override_reason)
    before = port_state(row)
    known = _by_serial(on_port(machines, row, switch, port))
    records = boot_records(row)
    if (why := should_stop()) is not None:
        raise PortRefused(f"not cycling switch {switch} port {port}: {why}")

    result = {"switch": switch, "port": port, "ok": False, "checked_in": None, "message": "", "before": before}
    t0 = clock()
    unsure = None
    try:
        answer = await sites.toggle("welland", str(port), switch)
    except SiteError as e:  # it may have reached the switch: never sent again, the port is watched
        unsure = wrap_untrusted(str(e))  # a site's error carries its words
        steps.append(f"the site's answer was lost ({unsure})")
    else:
        if answer.status == 429:
            when = f"in {answer.retry_after} seconds" if answer.retry_after is not None else "in about a minute"
            message = f"nothing was sent to the switch: the port was switched a moment ago; try again {when}"
            return {**result, "message": message, "retry_after": answer.retry_after, "steps": steps}
        if not 200 <= answer.status < 300:
            error = wrap_untrusted(str(answer.body.get("error") or "no message")[:MAX_ERROR_LEN])
            return {**result, "message": f"the site answered HTTP {answer.status}: {error}", "steps": steps}
        said = answer.body.get(str(port))
        plain = isinstance(said, list) and all(isinstance(s, str) for s in said)
        done = TOGGLE_ANSWERS.get(tuple(said)) if plain else None
        if done is None:
            said = wrap_untrusted(str(answer.body)[:MAX_ERROR_LEN])
            return {**result, "message": f"the switch did not confirm off, then on: {said}", "steps": steps}
        steps.append(f"{done} at +{clock() - t0:.0f} s")

    # The power is off by now, so whatever checked in until this reading did so before the cycle.
    try:
        row, machines = await _read(sites, switch, port)
        known |= _by_serial(on_port(machines, row, switch, port))
        records |= boot_records(row)  # until now they may be of the boot that was cut off
    except (SiteError, PortRefused) as e:
        why = e if isinstance(e, PortRefused) else wrap_untrusted(str(e))
        steps.append(f"not read again right after the toggle ({why}): a board that checked in just before it may count")

    timeline: list[str] = []
    boot: dict = {}  # what the site recorded of this boot
    last, after, after_at, unread = before, None, 0.0, 0
    while clock() - t0 < watch_s:
        await sleep(min(POLL_S, watch_s - (clock() - t0)))
        try:
            row, machines = await _read(sites, switch, port)
        except (SiteError, PortRefused):
            unread += 1
            continue
        at, now = clock() - t0, port_state(row)
        if (now["poe_state"], now["link"]) != (last["poe_state"], last["link"]):
            watts = f", {now['watts']} W" if now["watts"] else ""
            timeline.append(f"+{at:.0f} s: PoE {now['poe_state']}{watts}, {now['link']}")
        last, after, after_at = now, now, at
        was, boot = boot, boot_since(boot_records(row), records) or boot
        if boot != was:
            timeline.append(f"+{at:.0f} s: {boot_words(boot, row, records)}")
        back = [m for m in on_port(machines, row, switch, port) if _is_back(m, known.get(str(m.get("serial"))))]
        if back:
            result["checked_in"] = f"welland:{guard(back[0].get('hostname'), 'hostname')}"
            timeline.append(f"+{at:.0f} s: {result['checked_in']} checked in")
            break
    if unread:
        steps.append(f"{unread} readings of the site failed while watching")
    watched = f"{clock() - t0:.0f} s"
    if result["checked_in"]:
        result["ok"] = True
        message = f"{result['checked_in']} checked in after {watched}"
    elif after is None:
        result["ok"] = not unsure
        done = f"it is not known whether the port was cycled ({unsure})" if unsure else "the port was cycled"
        message = (
            f"{done}, and the site could not be read for {watched}, so it is not known what the device does: look at "
            "switch_ports before anything else"
        )
    elif unsure:
        message = (
            f"not known whether the port was cycled ({unsure}), and no board checked in within {watched}: look at "
            "switch_ports before trying again"
        )
    else:
        result["ok"] = True
        message = (
            f"the port was cycled, but no board checked in within {watched}; at +{after_at:.0f} s, the last "
            f"reading, the device was at PoE {after['poe_state']}, {after['link']}; {boot_words(boot, row, records)}. "
            "Do not cycle it again at once: tell the user"
        )
    return {**result, "message": message, "after": after, "boot": boot, "timeline": timeline, "steps": steps}


def _is_back(now: dict, before: dict | None) -> bool:
    """Whether this Pi, on the port now, checked in since the cycle. `before`: its entry read before it.

    A Pi that was checking in before may have done so once more just before it lost its power, so for it only
    a new boot counts. One that was new to the port or missing counts when its last_seen moved on."""
    if now.get("condition") == "missing":
        return False
    if before is None:
        return True
    if before.get("condition") != "missing":
        return _boot(now) is not None and _boot(now) != _boot(before)
    return str(now.get("last_seen") or "") > str(before.get("last_seen") or "")
