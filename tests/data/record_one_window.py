"""Record what the PUBLISHED fpgas-online-mcp 0.0.295 gives for one stated ~/Uploads window, for issue 61's tests that
one window keeps that rule exactly (tests/test_inuse.py, tests/test_power.py). Run it outside this repository, so that
the published package is the one imported, never this tree:

    uvx --from 'fpgas-online-mcp==0.0.295' python record_one_window.py > one_window_0.0.295.json
"""

import asyncio
import json
import math
from importlib.metadata import version

from fpgas_online_mcp import inuse, power

assert "site-packages" in inuse.__file__, inuse.__file__  # the published package, not a checkout
UP = "active: ~/Uploads change, {n} s ago"
W = (55.0, 70.0)
TMUX = "tmux window, key press 3 s ago"


def lst(*ages):
    return f"changes in ~/Uploads under 300 s (s ago): {' '.join(map(str, ages))}"


def out(verdict, *extra):
    lines = ["you: 1.2.3.4 port 5", "tmux: no clients (no server running)", *extra, f"verdict: {verdict}"]
    return "\n".join(lines) + "\n"


CASES = {
    "inside": (out("in use", UP.format(n=60), lst(60, 66)), W, False),
    "earlier visitor": (out("in use", UP.format(n=60), lst(60, 200)), W, False),
    "younger": (out("in use", UP.format(n=30), lst(30, 60)), W, False),
    "slack low in": (out("in use", UP.format(n=50), lst(50)), W, False),
    "slack low out": (out("in use", UP.format(n=49), lst(49)), W, False),
    "slack high in": (out("in use", UP.format(n=60), lst(60, 75)), W, False),
    "slack high out": (out("in use", UP.format(n=60), lst(60, 76)), W, False),
    "no list": (out("in use", UP.format(n=60)), W, False),
    "question": (out("in use", UP.format(n=60), "changes in ~/Uploads under 300 s (s ago): ?"), W, False),
    "cut": (out("in use", UP.format(n=60), lst(60, 61) + " and more"), W, False),
    "two lists": (out("in use", UP.format(n=60), lst(60), lst(60)), W, False),
    "disagrees": (out("in use", UP.format(n=60), lst(61)), W, False),
    "truncated": (out("in use", UP.format(n=60), lst(60)), W, True),
    "with another signal": (out("in use", UP.format(n=60), lst(60), f"active: {TMUX}"), W, False),
    "idle stated": (out("idle"), W, False),
    "no window": (out("in use", UP.format(n=60), lst(60)), None, False),
}
BOUNDS = {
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


class Claim:  # only what power_cycle reads before the check's "in use" ends it
    allow_unoffered = False
    override_reason = None


class Board:
    site = "welland"


async def in_use(*args, **kw):
    return inuse.Verdict("in use", ["board says: x"], "x")


rec = {"version": version("fpgas-online-mcp"), "parse": {}, "bounds": {}, "window_text": {}}
for name, (text, own, truncated) in CASES.items():
    result = list(inuse.parse_script_output(text, own, truncated))
    rec["parse"][name] = {"text": text, "own": own, "truncated": truncated, "result": result}
for name, (lo, hi, claim_age) in BOUNDS.items():
    try:
        o = inuse.own_uploads(lo, hi, 1.0, claim_age)
        rec["bounds"][name] = ["ok", o.lo_s, o.hi_s]
    except ValueError as e:
        rec["bounds"][name] = ["error", str(e)]
for w in [(60.4, 75.2), (0.0, 0.2), (-0.5, 3.0)]:
    rec["window_text"][str(list(w))] = inuse._window_text(w)
rec["at_script"] = list(inuse.OwnUploads(60.0, 75.0, at=10.0).at_script(12.0, 13.5))
stated = inuse.OwnUploads(60.4, 75.2, at=0.0)
r = asyncio.run(power.power_cycle(Board(), Claim(), None, None, inuse_check=in_use, own_uploads=stated))
rec["power_steps"] = r.steps
print(json.dumps(rec, indent=1, ensure_ascii=False))
