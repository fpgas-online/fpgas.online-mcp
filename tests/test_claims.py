"""Claims: advisory machine-local board reservations."""

import asyncio
import json
import logging
import os
import stat
from datetime import UTC, datetime, timedelta

import pytest

from fpgas_online_mcp.claims import RECENT_S, Claim, ClaimConflict, ClaimGone, ClaimStore
from fpgas_online_mcp.untrusted import wrap_untrusted as W

BOARD = "welland:sw1-p1"


class FakeClock:
    def __init__(self):
        self.now = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)

    def __call__(self):
        return self.now

    def advance(self, **kw):
        self.now += timedelta(**kw)


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def store(tmp_path, clock):
    return ClaimStore(tmp_path, clock)


async def test_default_30_minutes(store, clock):
    c = await store.claim(BOARD, None, "blink", "a@h")
    assert c.expires == clock.now + timedelta(minutes=30)
    assert c.started == clock.now
    assert c.board == BOARD and c.holder == "a@h" and c.purpose == "blink"
    assert c.claim_id.startswith("c-")
    assert c.override_reason is None and c.tt_state_at_claim is None
    assert store.get(c.claim_id) == c
    assert store.for_board(BOARD) == c


@pytest.mark.parametrize("minutes", [0, -5, 241])
async def test_minutes_out_of_range(store, minutes):
    with pytest.raises(ValueError, match="240"):
        await store.claim(BOARD, minutes, "x", "a@h")
    assert store.all() == []


async def test_max_240_ok(store, clock):
    c = await store.claim(BOARD, 240, "x", "a@h")
    assert c.expires == clock.now + timedelta(minutes=240)


async def test_renew_extends_keeps_started(store, clock):
    c = await store.claim(BOARD, 30, "one", "a@h")
    clock.advance(minutes=10)
    r = await store.claim(BOARD, 60, "two", "a@h", claim_id=c.claim_id)
    assert r.claim_id == c.claim_id
    assert r.started == c.started
    assert r.expires == clock.now + timedelta(minutes=60)
    assert r.purpose == "two"
    assert len(store.all()) == 1


async def test_renew_keeps_tt_state(store, clock, tmp_path):
    c = await store.claim(BOARD, 30, "one", "a@h")
    path = tmp_path / "claims" / "welland_sw1-p1.json"
    data = json.loads(path.read_text())
    data["tt_state_at_claim"] = "idle"
    path.write_text(json.dumps(data))
    r = await store.claim(BOARD, 30, "one", "a@h", claim_id=c.claim_id)
    assert r.tt_state_at_claim == "idle"


async def test_conflict(store):
    c = await store.claim(BOARD, 30, "blink", "a@h")
    with pytest.raises(ClaimConflict) as exc:
        await store.claim(BOARD, 30, "other", "b@h")
    assert exc.value.existing == c
    assert str(exc.value) == f"claimed by {W('a@h')} until 12:30 UTC ({W('blink')})"


async def test_override_reason_does_not_override_live_claim(store):
    await store.claim(BOARD, 30, "blink", "a@h")
    with pytest.raises(ClaimConflict):
        await store.claim(BOARD, 30, "x", "b@h", override_reason="urgent")


async def test_override_reason_stored(store):
    c = await store.claim(BOARD, 30, "x", "a@h", override_reason="owner said ok")
    assert store.get(c.claim_id).override_reason == "owner said ok"


async def test_claim_id_for_other_board(store):
    c = await store.claim(BOARD, 30, "x", "a@h")
    with pytest.raises(ValueError, match="other board|different board"):
        await store.claim("ps1:pi1", 30, "x", "a@h", claim_id=c.claim_id)


async def test_wrong_claim_id_on_claimed_board_conflicts(store):
    await store.claim(BOARD, 30, "x", "a@h")
    with pytest.raises(ClaimConflict):
        await store.claim(BOARD, 30, "x", "a@h", claim_id="c-nope")


async def test_release(store, tmp_path):
    c = await store.claim(BOARD, 30, "x", "a@h")
    await store.release(c.claim_id)
    assert store.get(c.claim_id) is None
    assert store.for_board(BOARD) is None
    assert not (tmp_path / "claims" / "welland_sw1-p1.json").exists()
    with pytest.raises(KeyError):
        await store.release(c.claim_id)


async def test_expiry_drops_claim_and_file(store, clock, tmp_path):
    c = await store.claim(BOARD, 30, "x", "a@h")
    clock.advance(minutes=30)
    assert store.get(c.claim_id) is None
    assert store.all() == []
    assert not (tmp_path / "claims" / "welland_sw1-p1.json").exists()
    c2 = await store.claim(BOARD, 30, "y", "b@h")
    assert c2.holder == "b@h"


async def test_expired_claim_id_cannot_renew_but_board_free(store, clock):
    c = await store.claim(BOARD, 30, "x", "a@h")
    clock.advance(minutes=31)
    with pytest.raises(ClaimGone, match="expired; claim again"):
        await store.claim(BOARD, 30, "x", "a@h", claim_id=c.claim_id)
    assert store.for_board(BOARD) is None  # no claim was created
    c2 = await store.claim(BOARD, 30, "x", "a@h")
    assert c2.started == clock.now and c2.claim_id != c.claim_id


async def test_released_claim_id_cannot_renew(store):
    c = await store.claim(BOARD, 30, "x", "a@h")
    await store.release(c.claim_id)
    with pytest.raises(ClaimGone):
        await store.claim(BOARD, 30, "x", "a@h", claim_id=c.claim_id)


async def test_survives_new_store(tmp_path, clock):
    c = await ClaimStore(tmp_path, clock).claim(BOARD, 30, "x", "a@h")
    again = ClaimStore(tmp_path, clock).get(c.claim_id)
    assert again is not None
    assert (again.board, again.started, again.expires) == (BOARD, c.started, c.expires)


async def test_file_format_and_modes(store, tmp_path):
    c = await store.claim(BOARD, 30, "blink", "a@h")
    d = tmp_path / "claims"
    f = d / "welland_sw1-p1.json"
    assert stat.S_IMODE(d.stat().st_mode) == 0o700
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    data = json.loads(f.read_text())
    assert data == {
        "claim_id": c.claim_id,
        "board": BOARD,
        "holder": "a@h",
        "purpose": "blink",
        "started": "2026-11-26T12:00:00Z",
        "expires": "2026-11-26T12:30:00Z",
        "override_reason": None,
        "tt_state_at_claim": None,
        "host": None,
        "allow_unoffered": False,
        "verdict_at_claim": None,
        "held_at_claim": None,
    }
    assert sorted(p.name for p in d.iterdir()) == [".lock", "welland_sw1-p1.json"]


async def test_concurrent_claims_one_conflict(store):
    results = await asyncio.gather(
        store.claim(BOARD, 30, "x", "a@h"),
        store.claim(BOARD, 30, "y", "b@h"),
        return_exceptions=True,
    )
    assert sum(isinstance(r, Claim) for r in results) == 1
    assert sum(isinstance(r, ClaimConflict) for r in results) == 1


async def test_holder_connected_means_a_call_in_the_last_30_minutes_in_memory(tmp_path, clock):
    """issue 63: a front end closes an idle connection, so the mark is a recent call, never an open connection."""
    store = ClaimStore(tmp_path, clock)
    c = await store.claim(BOARD, 120, "x", "a@h")
    assert c.holder_connected is False  # never seen: the claim still holds
    store.mark_seen("a@h")
    assert store.get(c.claim_id).holder_connected is True
    assert store.for_board(BOARD).holder_connected is True
    clock.advance(seconds=RECENT_S - 1)
    assert store.get(c.claim_id).holder_connected is True
    clock.advance(seconds=1)
    assert store.get(c.claim_id).holder_connected is False
    assert store.get(c.claim_id).expires == c.expires  # the mark changes nothing of the claim
    store.mark_seen("a@h")
    assert store.get(c.claim_id).holder_connected is True
    assert ClaimStore(tmp_path, clock).get(c.claim_id).holder_connected is False  # memory only


async def test_active_count_and_all(store, clock):
    a = await store.claim(BOARD, 30, "x", "a@h")
    await store.claim("ps1:pi1", 5, "y", "b@h")
    assert store.active_count() == 2
    assert len(store.all()) == 2
    assert a.claim_id in {c.claim_id for c in store.all()}
    clock.advance(minutes=6)
    assert store.active_count() == 1
    assert [c.claim_id for c in store.all()] == [a.claim_id]


async def test_corrupt_file_ignored_not_deleted(store, tmp_path, caplog):
    await store.claim(BOARD, 30, "x", "a@h")
    bad = tmp_path / "claims" / "ps1_pi1.json"
    bad.write_text("{not json")
    with caplog.at_level(logging.WARNING):
        assert len(store.all()) == 1
        assert store.for_board("ps1:pi1") is None
    assert bad.exists()
    assert "ps1_pi1.json" in caplog.text
    # a corrupt file does not block claiming... it is replaced by the new claim
    c = await store.claim("ps1:pi1", 30, "z", "a@h")
    assert store.for_board("ps1:pi1") == c


def test_corrupt_file_warned_once_per_mtime(store, tmp_path, caplog):
    bad = tmp_path / "claims" / "ps1_pi1.json"
    bad.parent.mkdir(parents=True)
    bad.write_text("{not json")
    with caplog.at_level(logging.WARNING):
        for _ in range(5):
            store.active_count()
        assert caplog.text.count("ps1_pi1.json") == 1
        st = bad.stat()
        bad.write_text("{still not json")
        os.utime(bad, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
        store.active_count()
        store.active_count()
        assert caplog.text.count("ps1_pi1.json") == 2


async def test_tt_state_at_claim_set_and_kept(store):
    c = await store.claim(BOARD, 30, "x", "a@h", tt_state_at_claim="idle")
    assert store.get(c.claim_id).tt_state_at_claim == "idle"
    r = await store.claim(BOARD, 30, "x", "a@h", claim_id=c.claim_id)
    assert r.tt_state_at_claim == "idle"
    r = await store.claim(BOARD, 30, "x", "a@h", claim_id=c.claim_id, tt_state_at_claim="busy")
    assert store.get(c.claim_id).tt_state_at_claim == "busy"


async def test_two_stores_same_dir_one_conflict(tmp_path, clock):
    a, b = ClaimStore(tmp_path, clock), ClaimStore(tmp_path, clock)
    results = await asyncio.gather(
        a.claim(BOARD, 30, "x", "a@h"),
        b.claim(BOARD, 30, "y", "b@h"),
        return_exceptions=True,
    )
    assert sum(isinstance(r, ClaimConflict) for r in results) == 1


async def test_dirs_are_private(tmp_path, clock):
    state = tmp_path / "new" / "state"
    await ClaimStore(state, clock).claim(BOARD, 30, "x", "a@h")
    assert stat.S_IMODE(state.stat().st_mode) == 0o700
    assert stat.S_IMODE((state / "claims").stat().st_mode) == 0o700


async def test_naive_times_read_as_utc(store, tmp_path):
    c = await store.claim(BOARD, 30, "x", "a@h")
    f = tmp_path / "claims" / "welland_sw1-p1.json"
    data = json.loads(f.read_text())
    data["started"], data["expires"] = "2026-11-26T12:00:00", "2026-11-26T12:30:00"
    f.write_text(json.dumps(data))
    got = store.get(c.claim_id)
    assert got.expires == datetime(2026, 11, 26, 12, 30, tzinfo=UTC)


async def test_expiry_does_not_delete_fresh_claim(store, clock, tmp_path):
    c = await store.claim(BOARD, 30, "x", "a@h")
    f = tmp_path / "claims" / "welland_sw1-p1.json"
    clock.advance(minutes=31)
    # another process replaced the file with a fresh claim after we parsed the old one
    fresh = json.loads(f.read_text())
    fresh.update(claim_id="c-fresh", expires="2026-11-26T14:00:00Z")
    f.write_text(json.dumps(fresh))
    store._drop_expired(f, c.claim_id)
    assert f.exists()


async def test_expired_read_does_not_block_while_other_store_holds_lock(tmp_path, clock):
    a, b = ClaimStore(tmp_path, clock), ClaimStore(tmp_path, clock)
    c = await a.claim(BOARD, 30, "x", "a@h")
    clock.advance(minutes=31)
    f = tmp_path / "claims" / "welland_sw1-p1.json"
    async with a._locked():
        assert b.all() == []  # returns promptly (would deadlock with a blocking flock)
        assert f.exists()  # drop skipped while the lock is busy
    assert b.get(c.claim_id) is None
    assert not f.exists()


# --- one claim per Pi: a Tiny Tapeout board and the welland Pi it is plugged into ----------------

TT = "tinytapeout:tt-de641070db746f27"
PI = "welland:pi-sw2-p7"


async def test_tt_claim_and_its_pi_exclude_each_other(store, clock):
    c = await store.claim(TT, 30, "chip test", "a@h", host=PI)
    assert c.host == PI and store.get(c.claim_id).host == PI
    with pytest.raises(ClaimConflict) as exc:
        await store.claim(PI, 30, "blink", "b@h")
    assert exc.value.existing == c and exc.value.shared == PI
    assert str(exc.value) == f"claimed by {W('a@h')} until 12:30 UTC ({W('chip test')}), which is on the same Pi ({PI})"
    await store.release(c.claim_id)
    pi = await store.claim(PI, 30, "blink", "b@h")
    with pytest.raises(ClaimConflict) as exc:
        await store.claim(TT, 30, "chip test", "a@h", host=PI)
    assert exc.value.existing == pi
    with pytest.raises(ClaimConflict):  # another Tiny Tapeout board on that Pi
        await store.claim("tinytapeout:tt09", 30, "x", "c@h", host=PI)


async def test_claims_on_other_pis_do_not_conflict(store):
    await store.claim(TT, 30, "x", "a@h", host=PI)
    await store.claim("welland:pi-sw2-p8", 30, "x", "b@h")
    await store.claim("tinytapeout:fpga-2", 30, "x", "c@h")  # host unknown (not connected): its own key
    assert len(store.all()) == 3


async def test_shared_finds_the_claim_on_the_same_hardware(store):
    c = await store.claim(TT, 30, "x", "a@h", host=PI)
    assert store.shared(PI, None) == c
    assert store.shared("tinytapeout:tt09", PI) == c
    assert store.shared(TT, PI) is None  # the same board is for_board's business
    assert store.shared("welland:pi-sw2-p8", None) is None


async def test_renewal_keeps_the_stored_host(store, clock):
    c = await store.claim(TT, 30, "x", "a@h", host=PI)
    r = await store.claim(TT, 60, "y", "a@h", claim_id=c.claim_id)
    assert r.host == PI
    r = await store.claim(TT, 60, "y", "a@h", claim_id=c.claim_id, host="welland:pi-sw2-p9")
    assert r.host == PI


async def test_old_claim_file_without_host(store, tmp_path):
    c = await store.claim(BOARD, 30, "x", "a@h")
    path = tmp_path / "claims" / "welland_sw1-p1.json"
    data = json.loads(path.read_text())
    del data["host"]
    path.write_text(json.dumps(data))
    assert store.get(c.claim_id).host is None


async def test_two_stores_race_for_a_tt_board_and_its_pi_one_wins(tmp_path, clock):
    a, b = ClaimStore(tmp_path, clock), ClaimStore(tmp_path, clock)
    for first, second in ((a, b), (b, a)):
        results = await asyncio.gather(
            first.claim(TT, 30, "chip", "a@h", host=PI),
            second.claim(PI, 30, "blink", "b@h"),
            return_exceptions=True,
        )
        won = [r for r in results if isinstance(r, Claim)]
        lost = [r for r in results if isinstance(r, ClaimConflict)]
        assert len(won) == 1 and len(lost) == 1 and lost[0].shared == PI
        await first.release(won[0].claim_id)


async def test_allow_unoffered_stored_and_read_back(store, tmp_path, clock):
    c = await store.claim(BOARD, 30, "x", "a@h", allow_unoffered=True)
    assert c.allow_unoffered is True
    data = json.loads((tmp_path / "claims" / "welland_sw1-p1.json").read_text())
    assert data["allow_unoffered"] is True
    assert ClaimStore(tmp_path, clock).get(c.claim_id).allow_unoffered is True  # another broker reads it
    other = await store.claim("welland:sw1-p2", 30, "x", "a@h")
    assert other.allow_unoffered is False


async def test_renewal_keeps_the_stored_allow_unoffered(store):
    c = await store.claim(BOARD, 30, "x", "a@h", allow_unoffered=True)
    r = await store.claim(BOARD, 60, "y", "a@h", claim_id=c.claim_id)
    assert r.allow_unoffered is True
    plain = await store.claim("welland:sw1-p2", 30, "x", "a@h")
    r = await store.claim("welland:sw1-p2", 60, "y", "a@h", claim_id=plain.claim_id, allow_unoffered=True)
    assert r.allow_unoffered is False  # a renewal never widens a claim (it skips the in-use check)


@pytest.mark.parametrize("value", [None, "yes", 1, "missing"])
async def test_old_or_odd_claim_file_reads_allow_unoffered_false(store, tmp_path, value):
    c = await store.claim(BOARD, 30, "x", "a@h", allow_unoffered=True)
    path = tmp_path / "claims" / "welland_sw1-p1.json"
    data = json.loads(path.read_text())
    if value == "missing":
        del data["allow_unoffered"]
    else:
        data["allow_unoffered"] = value
    path.write_text(json.dumps(data))
    assert store.get(c.claim_id).allow_unoffered is False


async def test_verdict_at_claim_stored_read_back_and_kept_on_renewal(store, tmp_path, clock):
    c = await store.claim(BOARD, 30, "x", "a@h", override_reason="down", verdict_at_claim="unknown")
    assert c.verdict_at_claim == "unknown"
    path = tmp_path / "claims" / "welland_sw1-p1.json"
    assert json.loads(path.read_text())["verdict_at_claim"] == "unknown"
    assert ClaimStore(tmp_path, clock).get(c.claim_id).verdict_at_claim == "unknown"  # another broker reads it
    r = await store.claim(BOARD, 60, "y", "a@h", claim_id=c.claim_id, verdict_at_claim="idle")
    assert r.verdict_at_claim == "unknown"  # a renewal keeps the stored verdict (it skips the check)


@pytest.mark.parametrize("value", [None, "busy", 1, "missing"])
async def test_old_or_odd_claim_file_reads_verdict_at_claim_none(store, tmp_path, value):
    c = await store.claim(BOARD, 30, "x", "a@h", verdict_at_claim="unknown")
    path = tmp_path / "claims" / "welland_sw1-p1.json"
    data = json.loads(path.read_text())
    if value == "missing":
        del data["verdict_at_claim"]
    else:
        data["verdict_at_claim"] = value
    path.write_text(json.dumps(data))
    assert store.get(c.claim_id).verdict_at_claim is None


async def test_held_at_claim_stored_read_back_and_kept_on_renewal(store, tmp_path, clock):
    c = await store.claim(BOARD, 30, "x", "a@h", override_reason="user ok", held_at_claim="b is held until t by p: w")
    assert ClaimStore(tmp_path, clock).get(c.claim_id).held_at_claim == "b is held until t by p: w"
    r = await store.claim(BOARD, 60, "y", "a@h", claim_id=c.claim_id, held_at_claim="another")
    assert r.held_at_claim == "b is held until t by p: w"  # a renewal keeps it, as it keeps override_reason
