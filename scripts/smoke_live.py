"""Live smoke test against the real fpgas.online sites, through the real broker.

Read-only by default: inventory of every site, board_status with the in-use check on welland
pi-sw1-p2 and ps1 pi21, and, for each of those boards that is idle, claim -> connect -> run `hostname` ->
release. `--power BOARD` (exact board id, e.g. welland:pi-sw1-p2) additionally does
claim -> power_cycle -> release on that board; it changes the board, so run it only on purpose. The
boards nobody may touch are refused: by name (PROTECTED) before anything else, and by what the board or
Pi turns out to be (PROTECTED_SERIALS) before it is claimed. Exits 1 when any step failed.

Uses the same path as the CLI: client.connect() starts the broker if needed. The holder is an
isolated "smoke:<pid>". Run: uv run python scripts/smoke_live.py [--power BOARD]
"""

import argparse
import asyncio
import json
import os
import re
import sys
import time

from fpgas_online_mcp.client import BrokerClient, BrokerError, connect

DEFAULT_BOARDS = ["welland:pi-sw1-p2", "ps1:pi21"]
# Never power-cycled by this script (common.md: other people's long-running work lives there).
PROTECTED = {
    "tinytapeout:fpga-1",
    "tinytapeout:fpga-2",  # and by its older name, its USB serial, below
    "tinytapeout:fpga-3",
    "tinytapeout:fpga-4",
    "tinytapeout:tt-fd1a167bd863a198",
    "welland:pi-sw2-p9",
    "welland:pi-sw2-p10",
    "welland:pi-sw2-p13",
    "welland:pi-sw2-p14",
    "ps1:pi3",
    "ps1:pi7",
}
# The Tiny Tapeout boards among them by USB serial, which stays with the board: its name and its Pi can
# change. Cycling a Pi cycles the board on it, so the Pi that carries one is refused too.
PROTECTED_SERIALS = {
    "fd1a167bd863a198",
    "4df39a7a6856f86f",
    "8c46329b33590ecb",
    "a2961e5cac65b25f",
}
failures: list[str] = []


def show(text: str, limit: int = 600) -> None:
    for line in text.splitlines() or [""]:
        print("    " + line[:limit])


async def step(label: str, c: BrokerClient, op: str, **args):
    """Call one op, print the elapsed time and a short result; return (result, error)."""
    t = time.monotonic()
    try:
        result = await c.call(op, **args)
        err = None
    except BrokerError as e:
        result, err = None, e
    dt = time.monotonic() - t
    print(f"[{dt:7.2f}s] {label}: {'ERROR ' + err.code if err else 'ok'}")
    if err:
        failures.append(label)
        show(err.message)
    return result, err


async def inventory(c: BrokerClient) -> None:
    r, _ = await step("list_boards (all sites)", c, "list_boards")
    if not r:
        return
    for site, info in sorted(r["sites"].items()):
        print(f"    {site}: {info.get('boards')} boards; {info.get('note')}; as_of {info.get('as_of')}")
    by_cond: dict[str, int] = {}
    col = r["columns"].index("condition")
    for row in r["boards"]:
        by_cond[str(row[col])] = by_cond.get(str(row[col]), 0) + 1
    print(f"    conditions in the (possibly cut) list: {by_cond}")
    if r.get("more"):
        print(f"    {r['more']}")


# A board's serial as board_status gives it when it has that form; any other text there comes wrapped as untrusted
# (fpgas_online_mcp.boards._HEX_ID), and counts as no serial here.
SERIAL = re.compile(r"(0x)?[0-9a-fA-F]{8,32}", re.ASCII)


def is_serial(value) -> bool:
    return isinstance(value, str) and SERIAL.fullmatch(value) is not None


def protected_among(serials: list) -> str | None:
    found = sorted(PROTECTED_SERIALS.intersection(str(s).lower() for s in serials if s))
    return f"it is or carries {', '.join(found)}, one of the boards never to touch" if found else None


def pi_refusal(pi: dict) -> str | None:
    """Why the welland Pi with this board_status must not be cycled, or None."""
    boards = pi.get("boards")
    if not boards:
        return "the Pi does not say which boards it carries"
    # Other kinds may have no serial: a Fomu has none. A type the server wrapped is of unknown kind.
    if any(str(b.get("type") or "TT").startswith(("TT", "<")) and not is_serial(b.get("id")) for b in boards):
        return "the Pi carries a Tiny Tapeout board, or one of unknown kind, that did not give its serial"
    return protected_among([b.get("id") for b in boards])


async def refusal(c: BrokerClient, target: str, board: dict) -> str | None:
    """Why --power must leave `target` alone, from its board_status, or None.

    What cannot be told counts as a reason: a Pi that does not say which boards it carries may carry
    a protected one. (ps1 never says it; its protected hosts are in PROTECTED by name.) Which boards a
    Pi carries is the broker's copy of the registry, up to a minute old: a board moved within that
    minute is not seen.
    """
    site = target.strip().partition(":")[0]
    if site == "welland":
        return pi_refusal(board)
    if site != "tinytapeout":
        return None
    # A cycle takes the whole Pi, so whatever else is on it counts too.
    serial, host = board.get("usb_serial"), board.get("host")
    if not is_serial(serial) or not host:
        return "its serial or its Pi is not known now"
    if host in PROTECTED:
        return f"it is on {host}, one of the boards never to touch"
    pi, _ = await step(f"board_status of its Pi {host}", c, "board_status", board=host, check_use=False)
    if not pi:
        return f"its Pi {host} could not be looked up"
    return protected_among([serial]) or pi_refusal(pi["board"])


async def exercise(c: BrokerClient, board: str, power: bool) -> None:
    print(f"\n== {board} ==")
    r, err = await step("board_status (in-use check)", c, "board_status", board=board)
    if err or not r:
        print("    skipped: no status")
        return
    why = await refusal(c, board, r["board"]) if power else None
    if why:
        print(f"    --power refuses {board}: {why}")
        failures.append("power_cycle refused")
        return
    use = r.get("in_use") or {}
    print(f"    verdict: {use.get('verdict')}; signals: {use.get('signals')}")
    if use.get("verdict") != "idle":
        print(f"    skipped claim/connect/run: verdict is {use.get('verdict')}, not idle")
        return
    claim, err = await step("claim_board", c, "claim_board", board=board, purpose="smoke test", minutes=10)
    if err or not claim:
        return
    cid = claim["claim_id"]
    try:
        if power:
            r, _ = await step("power_cycle", c, "power_cycle", board=board, claim_id=cid)
            if r:
                if not r["ok"]:
                    failures.append("power_cycle")
                print(f"    ok={r['ok']} seconds_to_back={r['seconds_to_back']} message={r['message']}")
                for s in r["steps"]:
                    print(f"      step: {s}")
        else:
            r, _ = await step("connect", c, "connect", board=board, claim_id=cid)
            if r:
                print(f"    alias {r['alias']}")
                print(f"    ssh: {r['ssh']}")
            r, _ = await step("run hostname", c, "run", board=board, claim_id=cid, command="hostname")
            if r:
                print(f"    exit_status={r['exit_status']} timed_out={r['timed_out']}")
                show(r["output"])
    finally:
        await step("release_board", c, "release_board", claim_id=cid)


async def main_async(power: str | None) -> int:
    t0 = time.monotonic()
    t = time.monotonic()
    c = await connect(f"smoke:{os.getpid()}")
    print(f"[{time.monotonic() - t:7.2f}s] connect to broker (started if needed), version {c.broker_version}")
    try:
        await inventory(c)
        if power:
            await exercise(c, power, True)
        else:
            for board in DEFAULT_BOARDS:
                await exercise(c, board, False)
        r, _ = await step("claims left over", c, "claims")
        if r:
            print("    " + json.dumps(r["claims"]))
    finally:
        await c.close()
    print(f"\ntotal {time.monotonic() - t0:.1f}s")
    if failures:
        print(f"FAILED steps: {', '.join(failures)}")
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--power", metavar="BOARD", help="also power-cycle this board (exact id, e.g. welland:pi-sw1-p2)")
    args = p.parse_args(argv)
    if args.power and ":" not in args.power:
        print("--power needs the exact board id '<site>:<name>'", file=sys.stderr)
        return 2
    if args.power and args.power.strip() in PROTECTED:
        print(f"--power refuses {args.power}: it is one of the boards never to touch", file=sys.stderr)
        return 2
    return asyncio.run(main_async(args.power))


if __name__ == "__main__":
    raise SystemExit(main())
