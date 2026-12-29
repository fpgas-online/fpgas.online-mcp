"""Broker protocol, lifecycle and start-up."""

import asyncio
import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest
from tmpdir import TEST_TMP

from fpgas_online_mcp import __version__, client, paths
from fpgas_online_mcp.broker import SOCK_NAME, Broker, Conn, serve
from fpgas_online_mcp.client import BrokerError
from fpgas_online_mcp.untrusted import wrap_untrusted as W

REPO_TMP = TEST_TMP


def _raw(sock_path: Path, *lines: dict) -> list[dict]:
    out = []
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(3)
        s.connect(str(sock_path))
        with s.makefile("rwb") as f:
            for line in lines:
                f.write(json.dumps(line).encode() + b"\n")
                f.flush()
                out.append(json.loads(f.readline()))
    return out


async def _wait_for_sock(sock: Path) -> None:
    async with asyncio.timeout(5):
        while not sock.exists():
            await asyncio.sleep(0.01)


@pytest.fixture
def env(monkeypatch):
    """Short XDG dirs (AF_UNIX paths are limited to 108 bytes); stops any broker spawned."""
    REPO_TMP.mkdir(exist_ok=True)
    d = Path(tempfile.mkdtemp(dir=REPO_TMP, prefix="b"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(d / "r"))
    monkeypatch.setenv("XDG_STATE_HOME", str(d / "s"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(d / "c"))
    monkeypatch.setenv("HOME", str(d / "h"))
    (d / "r").mkdir()
    yield d
    sock = d / "r" / "fpgas-online" / SOCK_NAME
    if sock.exists():
        try:
            pid = _raw(sock, {"id": 1, "op": "ping"})[0]["result"]["pid"]
            _raw(sock, {"id": 2, "op": "shutdown_if_idle"})
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        except OSError:
            pass
    shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
async def running(env):
    """An in-process broker on the runtime socket."""
    sock = paths.runtime_dir() / SOCK_NAME
    broker = Broker()
    task = asyncio.create_task(serve(sock, broker))
    await _wait_for_sock(sock)
    yield broker, sock
    broker.stop()
    await task


async def test_ping_roundtrip(running):
    broker, _ = running
    c = await client.connect("me@host", spawn=False)
    info = await c.call("ping")
    assert info["version"] == __version__ and info["protocol"] == 1
    assert info["pid"] == os.getpid()
    await c.close()


async def test_unknown_op_error_result(running):
    c = await client.connect("me@host", spawn=False)
    with pytest.raises(BrokerError) as e:
        await c.call("nope")
    assert e.value.code == "unknown_op"
    await c.close()


async def test_handler_errors_and_holder(running):
    broker, _ = running
    seen = []

    async def boom(args, conn):
        raise RuntimeError("secret detail")

    async def refuse(args, conn):
        raise BrokerError("nope", "not allowed")

    async def who(args, conn):
        return conn.holder

    broker.register("boom", boom)
    broker.register("refuse", refuse)
    broker.register("who", who)
    broker.on_connect = lambda conn: seen.append("c")
    broker.on_disconnect = lambda conn: seen.append(f"d:{conn.holder}")
    c = await client.connect("me@host", spawn=False)
    with pytest.raises(BrokerError) as e:
        await c.call("boom")
    assert e.value.code == "internal" and "secret" not in e.value.message
    with pytest.raises(BrokerError) as e:
        await c.call("refuse")
    assert (e.value.code, e.value.message) == ("nope", "not allowed")
    assert await c.call("who") == "me@host"
    await c.close()
    await asyncio.sleep(0.1)
    assert seen == ["c", "d:me@host"]


async def test_bad_json_keeps_connection(running):
    _, sock = running
    reader, writer = await asyncio.open_unix_connection(str(sock))
    writer.write(b"{not json\n")
    resp = json.loads(await reader.readline())
    assert resp["ok"] is False and resp["id"] is None
    assert resp["error"]["code"] == "bad_request"
    writer.write(b'{"id": 5, "op": "ping"}\n')
    assert json.loads(await reader.readline())["ok"] is True
    writer.close()
    await writer.wait_closed()


async def test_overlong_line_closes(running):
    _, sock = running
    reader, writer = await asyncio.open_unix_connection(str(sock))
    writer.write(b"x" * (1024 * 1024 + 10) + b"\n")
    resp = json.loads(await reader.readline())
    assert resp["error"]["code"] == "bad_request"
    assert await reader.readline() == b""
    writer.close()
    await writer.wait_closed()


async def test_socket_mode_0600(running):
    _, sock = running
    assert stat.S_IMODE(sock.stat().st_mode) == 0o600


async def test_idle_exit(env):
    sock = paths.runtime_dir() / SOCK_NAME
    await asyncio.wait_for(serve(sock, Broker(), idle_exit_s=0.2), timeout=5)
    assert not sock.exists()


async def test_idle_exit_waits_for_claims(env):
    sock = paths.runtime_dir() / SOCK_NAME
    claims = [1]
    task = asyncio.create_task(serve(sock, Broker(active_claims=lambda: claims[0]), idle_exit_s=0.2))
    await asyncio.sleep(0.6)
    assert not task.done()
    claims[0] = 0
    await asyncio.wait_for(task, timeout=5)


async def test_shutdown_if_idle(env):
    sock = paths.runtime_dir() / SOCK_NAME
    claims = [1]
    task = asyncio.create_task(serve(sock, Broker(active_claims=lambda: claims[0])))
    await _wait_for_sock(sock)
    c = await client.connect("h", spawn=False)
    with pytest.raises(BrokerError) as e:
        await c.call("shutdown_if_idle")
    assert e.value.code == "busy"
    claims[0] = 0
    await c.call("shutdown_if_idle")
    await asyncio.wait_for(task, timeout=5)
    assert not sock.exists()
    await c.close()


async def test_two_clients_spawn_one_broker(env):
    a, b = await asyncio.gather(client.connect("a@h"), client.connect("b@h"))
    pa, pb = (await a.call("ping"))["pid"], (await b.call("ping"))["pid"]
    assert pa == pb != os.getpid()
    assert (paths.state_dir() / "broker.log").exists()
    await a.close()
    await b.close()


async def test_stale_socket_replaced(env):
    sock = paths.runtime_dir() / SOCK_NAME
    s = socket.socket(socket.AF_UNIX)
    s.bind(str(sock))
    s.close()  # leaves a socket file nobody listens on
    c = await client.connect("a@h")
    assert (await c.call("ping"))["pid"] != os.getpid()
    await c.close()


async def _old_broker(env, claims):
    sock = paths.runtime_dir() / SOCK_NAME
    broker = Broker(active_claims=lambda: claims)
    broker.version = "0.0.1"
    task = asyncio.create_task(serve(sock, broker))
    await _wait_for_sock(sock)
    return task


async def test_version_mismatch_restarts_when_idle(env):
    old = await _old_broker(env, 0)
    c = await client.connect("a@h")
    info = await c.call("ping")
    assert info["version"] == __version__ and info["pid"] != os.getpid()
    await asyncio.wait_for(old, timeout=5)
    await c.close()


async def test_older_broker_with_claims_is_used(env):
    old = await _old_broker(env, 1)
    c = await client.connect("a@h")
    assert c.broker_version == "0.0.1" and (await c.call("ping"))["pid"] == os.getpid()
    assert not old.done()
    await c.close()
    old.cancel()
    with pytest.raises(asyncio.CancelledError):
        await old


async def test_older_broker_with_other_client_is_kept(env):
    old = await _old_broker(env, 0)
    other = await client.connect("old@h", spawn=False)  # an old session's open connection
    c = await client.connect("new@h")
    assert c.broker_version == "0.0.1"
    assert (await other.call("ping"))["pid"] == os.getpid()  # the old session still works
    assert not old.done()
    await other.close()
    await c.close()
    old.cancel()
    with pytest.raises(asyncio.CancelledError):
        await old


async def test_newer_broker_is_used_not_replaced(env):
    sock = paths.runtime_dir() / SOCK_NAME
    broker = Broker()
    broker.version = "99.0.0"
    task = asyncio.create_task(serve(sock, broker))
    await _wait_for_sock(sock)
    c = await client.connect("a@h")
    assert c.broker_version == "99.0.0" and (await c.call("ping"))["pid"] == os.getpid()
    await c.close()
    assert not task.done()
    broker.stop()
    await task


async def test_protocol_mismatch_refused(env):
    sock = paths.runtime_dir() / SOCK_NAME
    broker = Broker()
    broker.version, broker.protocol = "99.0.0", 2
    task = asyncio.create_task(serve(sock, broker))
    await _wait_for_sock(sock)
    with pytest.raises(BrokerError) as e:
        await client.connect("a@h")
    assert e.value.code == "protocol" and "99.0.0" in e.value.message and "protocol 2" in e.value.message
    assert not task.done()
    broker.stop()
    await task


async def test_two_versions_alternate_without_restarts(env, monkeypatch):
    """An old and a new front end take turns: neither replaces the broker the other is using."""
    sock = paths.runtime_dir() / SOCK_NAME
    broker = Broker()  # the current version
    task = asyncio.create_task(serve(sock, broker))
    await _wait_for_sock(sock)
    new = await client.connect("new@h")
    for _ in range(3):
        monkeypatch.setattr(client, "__version__", "0.0.1")
        old = await client.connect("old@h")
        monkeypatch.setattr(client, "__version__", __version__)  # not undo(): that would drop env's XDG dirs
        assert old.broker_version == __version__
        assert (await old.call("ping"))["pid"] == os.getpid()
        assert (await new.call("ping"))["pid"] == os.getpid()
        await old.close()
    assert not task.done()
    await new.close()
    broker.stop()
    await task


def test_version_tuple():
    assert client.version_tuple("0.10.2") > client.version_tuple("0.9.9")
    assert client.version_tuple("1.0") == (1, 0)
    assert client.version_tuple("1.2rc1") == (1, 2)
    assert client.version_tuple("dev") == (0,)
    assert client.version_tuple("0.0.85+dirty") == (0, 0, 85)


async def test_shutdown_refused_while_other_clients_connected(running):
    broker, _ = running
    a = await client.connect("a@h", spawn=False)
    b = await client.connect("b@h", spawn=False)
    with pytest.raises(BrokerError) as e:
        await a.call("shutdown_if_idle")
    assert e.value.code == "busy" and "other client" in e.value.message
    await b.close()
    await asyncio.sleep(0.1)
    assert await a.call("shutdown_if_idle") == {"stopping": True}
    await a.close()


async def test_shutdown_refused_while_requests_in_flight():
    broker = Broker()
    gate = asyncio.Event()

    async def slow(args, conn):
        await gate.wait()
        return "done"

    broker.register("slow", slow)
    a, b = Conn(), Conn()
    t = asyncio.create_task(broker.dispatch({"id": 1, "op": "slow"}, a))
    await asyncio.sleep(0)
    resp = await broker.dispatch({"id": 2, "op": "shutdown_if_idle"}, b)
    assert resp["error"]["code"] == "busy" and "other requests" in resp["error"]["message"]
    gate.set()
    assert (await t)["result"] == "done"
    assert (await broker.dispatch({"id": 3, "op": "shutdown_if_idle"}, b))["ok"] is True


async def test_shutdown_keeps_successor_socket(env):
    sock = paths.runtime_dir() / SOCK_NAME
    broker = Broker()
    task = asyncio.create_task(serve(sock, broker))
    await _wait_for_sock(sock)
    sock.unlink()  # a successor broker B takes over the path
    successor = socket.socket(socket.AF_UNIX)
    successor.bind(str(sock))
    try:
        broker.stop()
        await task
        assert sock.exists()
    finally:
        successor.close()


async def test_cancelled_call_does_not_desync(running):
    broker, _ = running

    async def slow(args, conn):
        await asyncio.sleep(0.3)
        return "slow"

    broker.register("slow", slow)
    c = await client.connect("h", spawn=False)
    t = asyncio.create_task(c.call("slow"))
    await asyncio.sleep(0.1)
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    with pytest.raises(BrokerError) as e:
        await c.call("ping")
    assert e.value.code == "disconnected"


async def test_stale_reply_is_skipped(env):
    sock = paths.runtime_dir() / SOCK_NAME

    async def fake(reader, writer):
        await reader.readline()
        writer.write(b'{"id":99,"ok":true,"result":"stale"}\n{"id":1,"ok":true,"result":"fresh"}\n')
        await writer.drain()
        writer.close()

    server = await asyncio.start_unix_server(fake, path=str(sock))
    reader, writer = await asyncio.open_unix_connection(str(sock))
    c = client.BrokerClient(reader, writer, "h")
    assert await c.call("x") == "fresh"
    await c.close()
    server.close()
    await server.wait_closed()


def test_failed_spawn_is_a_broker_error(env, monkeypatch):
    def fail(*a, **k):
        raise subprocess.CalledProcessError(1, a[0])

    paths.state_dir()  # created as the real _spawn expects
    monkeypatch.setattr(client.subprocess, "run", fail)
    with pytest.raises(BrokerError) as e:
        client._spawn()
    assert e.value.code == "start_failed" and "broker.log" in e.value.message


async def test_a_broker_that_dies_while_starting_is_reported_at_once(env, monkeypatch):
    monkeypatch.setattr(client, "_DETACH", client._DETACH.replace("fpgas_online_mcp.broker", "fpgas_online_mcp.none"))
    started = time.monotonic()
    with pytest.raises(BrokerError) as e:
        await client.connect("a@h")
    assert e.value.code == "start_failed" and "exited while starting" in e.value.message
    assert time.monotonic() - started < client.START_TIMEOUT_S / 2
    assert "fpgas_online_mcp.none" in (paths.state_dir() / "broker.log").read_text()


def test_a_zombie_is_not_running():
    p = subprocess.Popen(["true"])
    os.waitid(os.P_PID, p.pid, os.WEXITED | os.WNOWAIT)  # it has exited, and stays a zombie until p.wait()
    assert client._running(p.pid) is False
    p.wait()
    assert client._running(os.getpid()) is True


async def test_a_slow_broker_is_waited_for(env, monkeypatch):
    code = "import runpy, time; time.sleep(6); runpy.run_module('fpgas_online_mcp.broker', run_name='__main__')"
    slow = client._DETACH.replace("'-m', 'fpgas_online_mcp.broker'", f"'-c', {code!r}")
    assert slow != client._DETACH
    monkeypatch.setattr(client, "_DETACH", slow)
    c = await client.connect("a@h")
    assert (await c.call("ping"))["pid"] != os.getpid()
    await c.close()


async def test_ping_says_the_last_activity_window(running, own_config_dir):
    c = await client.connect("me@host", spawn=False)
    assert (await c.call("ping"))["last_activity_s"] == 300
    (own_config_dir / "fpgas-online").mkdir(mode=0o700, exist_ok=True)
    (own_config_dir / "fpgas-online" / "config.toml").write_text('last_activity = "10m"\n')
    assert (await c.call("ping"))["last_activity_s"] == 600
    (own_config_dir / "fpgas-online" / "config.toml").write_text('last_activity = "soon"\n')
    said = (await c.call("ping"))["last_activity_s"]
    assert isinstance(said, str) and "config.toml" in said and "soon" in said
    await c.close()


async def test_ping_never_fails_on_the_config(running, monkeypatch):
    """ping is the handshake: a config directory that cannot be made must not break every connection."""
    from fpgas_online_mcp import config  # noqa: PLC0415

    def broken():
        raise PermissionError("read-only file system")

    monkeypatch.setattr(config, "path", broken)
    c = await client.connect("me@host", spawn=False)
    info = await c.call("ping")
    assert info["config_file"] is None and "read-only" in info["last_activity_s"]
    await c.close()


# --- issue 63: a broker is replaced although sessions were open ----------------------------------------------


async def test_a_session_that_stopped_calling_no_longer_keeps_the_broker_from_being_replaced(env):
    """A front end closes a pooled connection after idle_close_s, so a newer client can then replace the broker."""
    from fpgas_online_mcp.mcp_server import Frontend

    old = await _old_broker(env, 0)
    fe = Frontend("s:1@h", connect=lambda h: client.connect(h, spawn=False), idle_close_s=0.2)
    await fe.call("ping")  # the session's pooled connection to the old broker
    kept = await client.connect("new:1@h")
    assert kept.broker_version == "0.0.1" and not old.done()  # busy: the session's connection is open
    await kept.close()
    await asyncio.sleep(0.5)  # past idle_close_s: the session closed its connection
    assert fe._idle == []
    c = await client.connect("new:2@h")
    assert c.broker_version == __version__ and (await c.call("ping"))["pid"] != os.getpid()
    await asyncio.wait_for(old, timeout=5)
    assert (await fe.call("ping"))["version"] == __version__  # the session's next call reaches the new broker
    await fe.close()
    await c.close()


async def test_a_live_claim_blocks_the_replacement_with_every_connection_closed(env):
    from fpgas_online_mcp.claims import ClaimStore

    store = ClaimStore(paths.state_dir())
    claim = await store.claim("welland:pi-sw1-p2", 30, "x", "a:1@h")
    files = sorted((paths.state_dir() / "claims").glob("*.json"))
    before = {f.name: f.read_bytes() for f in files}
    as_read = store.get(claim.claim_id)
    sock = paths.runtime_dir() / SOCK_NAME
    broker = Broker(active_claims=store.active_count)
    broker.version = "0.0.1"
    old = asyncio.create_task(serve(sock, broker))
    await _wait_for_sock(sock)
    c = await client.connect("new:1@h")  # no other connection at all
    assert c.broker_version == "0.0.1" and not old.done()
    after = {f.name: f.read_bytes() for f in sorted((paths.state_dir() / "claims").glob("*.json"))}
    assert after == before and store.get(claim.claim_id) == as_read
    await c.close()
    broker.stop()
    await old


async def test_a_client_that_finds_no_broker_during_a_replacement_finds_the_new_one(env, monkeypatch):
    """The newer client holds the start-up lock from its request to stop until its own broker answers, so a client
    arriving in between waits and then finds that broker: it never starts one of its own there."""
    old = await _old_broker(env, 0)
    spawned_by = []
    real_spawn, real_gone = client._spawn, client._wait_gone

    def spawn():
        spawned_by.append(asyncio.current_task().get_name())
        return real_spawn()

    arrived = []

    async def gone():
        await real_gone()  # the old broker's socket is gone: a client arriving now finds no broker
        arrived.append(asyncio.create_task(client.connect("late:1@h"), name="late"))
        await asyncio.sleep(0.3)  # let it run as far as it can before this client starts its broker

    monkeypatch.setattr(client, "_spawn", spawn)
    monkeypatch.setattr(client, "_wait_gone", gone)
    c = await asyncio.create_task(client.connect("new:1@h"), name="new")
    late = await asyncio.wait_for(arrived[0], timeout=10)
    assert spawned_by == ["new"]  # the late client started nothing
    assert (await late.call("ping"))["pid"] == (await c.call("ping"))["pid"] != os.getpid()
    await asyncio.wait_for(old, timeout=5)
    await late.close()
    await c.close()


def _lock_is_free() -> bool:
    """Whether broker.lock can be taken now (tried from a fresh file description, released at once)."""
    import fcntl

    fd = os.open(paths.runtime_dir() / "broker.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    finally:
        os.close(fd)
    return True


@pytest.mark.parametrize("how", ["spawn fails", "never answers"])
async def test_the_lock_is_released_when_the_new_broker_does_not_start(env, monkeypatch, how):
    """The newer client stopped the old broker but its own never answers: the error is the one a failed start always
    gave, the lock is free again, and the next client starts a broker."""
    old = await _old_broker(env, 0)
    if how == "spawn fails":

        def spawn():
            raise BrokerError("start_failed", "could not start the broker (exit 1); see the log")

        want = "could not start the broker (exit 1)"
    else:
        sleeper = subprocess.Popen(["sleep", "30"])  # a pid that lives but never serves the socket

        def spawn():
            return sleeper.pid

        monkeypatch.setattr(client, "START_TIMEOUT_S", 0.5)
        want = "the broker did not start within 0s"  # START_TIMEOUT_S formatted as before: :.0f
    real_spawn = client._spawn
    monkeypatch.setattr(client, "_spawn", spawn)
    with pytest.raises(BrokerError) as e:
        await client.connect("new:1@h")
    assert e.value.code == "start_failed" and want in e.value.message, e.value.message
    await asyncio.wait_for(old, timeout=5)  # the old broker did stop
    assert _lock_is_free()
    monkeypatch.setattr(client, "_spawn", real_spawn)
    c = await client.connect("next:1@h")
    assert c.broker_version == __version__ and (await c.call("ping"))["pid"] != os.getpid()
    await c.close()
    if how == "never answers":
        sleeper.kill()
        sleeper.wait()


async def test_a_busy_answer_frees_the_lock_at_once_and_the_call_runs_on_the_old_broker(env):
    old = await _old_broker(env, 0)
    other = await client.connect("old:1@h", spawn=False)  # another session's open connection: busy
    c = await client.connect("new:1@h")
    assert _lock_is_free()
    assert c.broker_version == "0.0.1" and (await c.call("ping"))["pid"] == os.getpid() and not old.done()
    await c.close()
    await other.close()
    old.cancel()
    with pytest.raises(asyncio.CancelledError):
        await old


async def test_a_client_killed_while_it_holds_the_lock_frees_it(env):
    """The lock is a flock on a file: the kernel releases it when its holder dies."""
    holder = env / "hold_lock.py"
    holder.write_text(
        "import asyncio, sys\n"
        "from fpgas_online_mcp import client\n"
        "async def main():\n"
        "    async with client._start_lock():\n"
        "        print('held', flush=True)\n"
        "        await asyncio.sleep(60)\n"
        "asyncio.run(main())\n"
    )
    child = subprocess.Popen([sys.executable, str(holder)], stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "held"
        assert not _lock_is_free()
        child.kill()
        child.wait(timeout=5)
        assert _lock_is_free()
        c = await client.connect("next:1@h")  # starts a broker under the lock the dead client held
        assert (await c.call("ping"))["pid"] != os.getpid()
        await c.close()
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()


async def test_a_client_holding_the_lock_does_not_stall_a_newer_client_at_an_older_broker(env):
    """While somebody else holds the lock (starting or replacing a broker), a newer client at an older broker does not
    wait for it: it keeps using the older broker, as on a busy answer."""
    import fcntl

    old = await _old_broker(env, 0)
    fd = os.open(paths.runtime_dir() / "broker.lock", os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # held, and never let go during the call
    try:
        c = await asyncio.wait_for(client.connect("new:1@h"), timeout=2)
        assert c.broker_version == "0.0.1" and not old.done()
        await c.close()
    finally:
        os.close(fd)
    old.cancel()
    with pytest.raises(asyncio.CancelledError):
        await old


async def test_two_newer_clients_at_the_same_moment_end_on_one_broker_without_waiting_long(env):
    """Whichever way they interleave, both end on the same broker well inside the normal start time; neither raises."""
    old = await _old_broker(env, 0)
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    a, b = await asyncio.wait_for(asyncio.gather(client.connect("a:1@h"), client.connect("b:1@h")), timeout=20)
    took = loop.time() - t0
    assert (await a.call("ping"))["pid"] == (await b.call("ping"))["pid"]
    assert took < client.START_TIMEOUT_S, took
    assert _lock_is_free()
    await a.close()
    await b.close()
    if not old.done():  # each kept the other from replacing it: the next newer client does, once both are gone
        c = await client.connect("c:1@h")
        assert c.broker_version == __version__
        await asyncio.wait_for(old, timeout=5)
        await c.close()


async def test_a_lock_held_too_long_fails_loud_instead_of_stopping_every_client(env, monkeypatch):
    """No broker runs and a hung process keeps the start-up lock: the client fails after LOCK_TIMEOUT_S, naming it."""
    import fcntl

    monkeypatch.setattr(client, "LOCK_TIMEOUT_S", 0.5)
    fd = os.open(paths.runtime_dir() / "broker.lock", os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        with pytest.raises(BrokerError) as e:
            await asyncio.wait_for(client.connect("new:1@h"), timeout=5)
    finally:
        os.close(fd)
    assert e.value.code == "start_failed" and "broker.lock" in e.value.message and "hung" in e.value.message


def test_the_lock_limit_covers_the_longest_hold():
    assert client.LOCK_TIMEOUT_S > client.STOP_TIMEOUT_S + client.START_TIMEOUT_S


# --- issue 63 part 2: the broker's idle rule ignores connections idle for idle_conn_s --------------------------------


async def _old_broker_with(env, claims=lambda: 0, idle_conn_s=0.2):
    sock = paths.runtime_dir() / SOCK_NAME
    broker = Broker(active_claims=claims, idle_conn_s=idle_conn_s)
    broker.version = "0.0.1"
    task = asyncio.create_task(serve(sock, broker))
    await _wait_for_sock(sock)
    return broker, task


async def test_a_connection_idle_past_the_limit_no_longer_keeps_an_older_broker(env):
    """An old front end keeps its connection open; once it made no call for idle_conn_s a newer client replaces the
    broker, and that connection is closed."""
    broker, old = await _old_broker_with(env)
    other = await client.connect("old:1@h", spawn=False)
    await asyncio.sleep(0.4)  # connected long ago: what counts is its last call
    await other.call("ping")
    probe = await client.connect("probe:1@h", spawn=False)
    with pytest.raises(BrokerError) as e:
        await probe.call("shutdown_if_idle")
    assert e.value.code == "busy" and W("old:1@h") in e.value.message and f"(version {__version__})" in e.value.message
    assert "in the last 0 s" in e.value.message, e.value.message
    await probe.close()
    await asyncio.sleep(0.4)
    c = await client.connect("new:1@h")
    assert c.broker_version == __version__
    await asyncio.wait_for(old, timeout=5)
    with pytest.raises(BrokerError) as e:
        await other.call("ping")
    assert e.value.code == "disconnected"
    await other.close()
    await c.close()


async def test_a_session_keeping_an_idle_connection_across_a_replacement_loses_one_call_and_nothing_runs(env):
    """A front end that keeps its pooled connection (as every one before 0.0.299 does; here this version's, with its
    idle close off), its broker replaced while the connection is idle: a read-only call is retried and works; any other
    fails once with the lost-connection text and is not run; the next call works, on the new broker. (What a front end
    from before this change shows instead: test_mcp, test_a_session_from_before_this_change_sees_only_...)"""
    from fpgas_online_mcp import mcp_server

    broker, old = await _old_broker_with(env)
    ran = []

    async def record(args, conn):
        ran.append(args)
        return {"done": True}

    broker.register("power_cycle", record)
    no_spawn = lambda h: client.connect(h, spawn=False)  # noqa: E731 - so neither replaces the old broker itself
    old_fe = mcp_server.Frontend("oldfe:1@h", connect=no_spawn, idle_close_s=10**6)  # never closes it
    reader_fe = mcp_server.Frontend("oldfe:2@h", connect=no_spawn, idle_close_s=10**6)
    assert (await old_fe.call("ping"))["version"] == "0.0.1"
    assert (await reader_fe.call("ping"))["version"] == "0.0.1"
    old_fe._connect = reader_fe._connect = client.connect  # from now on they start or find a broker, as sessions do
    await asyncio.sleep(0.4)
    c = await client.connect("new:1@h")
    assert c.broker_version == __version__
    await asyncio.wait_for(old, timeout=5)
    with pytest.raises(BrokerError) as e:
        await old_fe.call("power_cycle", board="welland:pi-sw1-p2", claim_id="x")
    text = mcp_server._error_text(e.value, "power_cycle")
    assert text == (
        "Error: lost the connection to the local fpgas-online broker; retry the call (it restarts on demand)."
    )
    assert ran == []  # not run: the old broker never read it, the new one never got it
    assert (await old_fe.call("ping"))["version"] == __version__  # the next call works, on the new broker
    assert (await reader_fe.call("claims"))["claims"] == []  # read-only: retried at once, no error at all
    await old_fe.close()
    await reader_fe.close()
    await c.close()


async def test_a_request_that_arrives_once_the_broker_is_stopping_is_never_run(env, monkeypatch):
    broker, old = await _old_broker_with(env)
    ran = []

    async def record(args, conn):
        ran.append(args)
        return {}

    broker.register("record", record)
    idle = await client.connect("idle:1@h", spawn=False)
    await idle.call("ping")
    await asyncio.sleep(0.4)  # idle past the limit
    late = []
    real = broker._handlers["shutdown_if_idle"]

    async def shutdown(args, conn):
        result = await real(args, conn)  # accepted: the broker is stopping
        late.append(asyncio.create_task(idle.call("record")))  # the idle client sends a request now
        await asyncio.wait({late[0]}, timeout=5)  # answered (run) or its connection closed (not run)
        return result

    broker.register("shutdown_if_idle", shutdown)
    stopper = await client.connect("stopper:1@h", spawn=False)
    assert (await stopper.call("shutdown_if_idle")) == {"stopping": True}
    await asyncio.wait_for(old, timeout=5)
    with pytest.raises(BrokerError) as e:
        await late[0]
    assert e.value.code == "disconnected" and ran == []
    await idle.close()
    await stopper.close()


async def test_a_long_call_in_flight_keeps_the_broker_past_the_idle_time_and_is_never_cut(env):
    broker, old = await _old_broker_with(env)
    release = asyncio.Event()

    async def slow(args, conn):
        await release.wait()
        return {"finished": True}

    broker.register("slow", slow)
    a = await client.connect("long:1@h", spawn=False)
    call = asyncio.create_task(a.call("slow"))
    await asyncio.sleep(0.6)  # three idle times with the call in flight
    b = await client.connect("stopper:1@h", spawn=False)
    with pytest.raises(BrokerError) as e:
        await b.call("shutdown_if_idle")
    assert e.value.code == "busy" and "a call running for " + W("long:1@h") in e.value.message, e.value.message
    rows = {r["holder"]: r["keeps_busy"] for r in (await b.call("connections"))["connections"]}
    assert rows[W("long:1@h")] is True  # its call is older than the idle time but still running
    c = await client.connect("new:1@h")  # a newer client keeps the old broker too
    assert c.broker_version == "0.0.1" and not call.done()
    await c.close()
    release.set()
    assert (await call) == {"finished": True}
    await asyncio.sleep(0.4)
    assert (await b.call("shutdown_if_idle")) == {"stopping": True}
    await asyncio.wait_for(old, timeout=5)
    await a.close()
    await b.close()


async def test_a_live_claim_blocks_the_replacement_with_every_connection_idle_past_the_limit(env):
    from fpgas_online_mcp.claims import ClaimStore

    store = ClaimStore(paths.state_dir())
    claim = await store.claim("welland:pi-sw1-p2", 30, "x", "a:1@h")
    before = {f.name: f.read_bytes() for f in sorted((paths.state_dir() / "claims").glob("*.json"))}
    as_read = store.get(claim.claim_id)
    broker, old = await _old_broker_with(env, claims=store.active_count)
    idle = await client.connect("a:1@h", spawn=False)
    await idle.call("ping")
    await asyncio.sleep(0.4)
    c = await client.connect("new:1@h")
    assert c.broker_version == "0.0.1" and not old.done()
    with pytest.raises(BrokerError) as e:
        await c.call("shutdown_if_idle")
    assert e.value.message == "the broker has active claims"
    after = {f.name: f.read_bytes() for f in sorted((paths.state_dir() / "claims").glob("*.json"))}
    assert after == before and store.get(claim.claim_id) == as_read
    assert (await idle.call("ping"))["version"] == "0.0.1"  # its connection was not closed
    await idle.close()
    await c.close()
    broker.stop()
    await old


async def test_connections_lists_holders_and_versions_wrapped_and_nothing_else(env):
    broker, old = await _old_broker_with(env)
    a = await client.connect("a:1@h", spawn=False)
    await a.call("ping")
    await asyncio.sleep(0.4)
    b = await client.connect("b:1@h", spawn=False)
    res = await b.call("connections")
    assert res == {
        "idle_after_s": 0.2,
        "connections": [
            {"holder": W("b:1@h"), "version": __version__, "keeps_busy": True, "this": True},
            {"holder": W("a:1@h"), "version": __version__, "keeps_busy": False, "this": False},
        ],
    }
    await a.close()
    await b.close()
    broker.stop()
    await old


async def test_a_version_not_of_a_versions_form_is_wrapped():
    from fpgas_online_mcp.broker import Conn

    broker = Broker()
    conn = Conn()
    broker.conns.add(conn)
    await broker.dispatch({"id": 1, "op": "ping", "holder": "h", "version": "1.0 <x>"}, conn)
    res = await broker.dispatch({"id": 2, "op": "connections"}, conn)
    assert res["result"]["connections"][0]["version"] == W("1.0 <x>")


async def test_an_accepted_shutdown_stops_the_broker_even_if_the_asker_hung_up_before_its_answer(env):
    broker, old = await _old_broker_with(env)
    reader, writer = await asyncio.open_unix_connection(str(paths.runtime_dir() / SOCK_NAME))
    writer.write(b'{"id": 1, "op": "shutdown_if_idle", "args": {}}\n')
    await writer.drain()
    writer.close()  # gone before the answer
    await asyncio.wait_for(old, timeout=5)  # the broker stopped: it does not linger, dropping every request


async def test_a_request_answered_unknown_op_counts_as_a_call(env):
    """A newer client calling an op the older broker lacks is still using it: it keeps the broker busy."""
    broker, old = await _old_broker_with(env)
    other = await client.connect("newer:1@h", spawn=False)
    await asyncio.sleep(0.4)  # idle past the limit since it connected
    with pytest.raises(BrokerError) as e:
        await other.call("no_such_op")
    assert e.value.code == "unknown_op"
    probe = await client.connect("probe:1@h", spawn=False)
    with pytest.raises(BrokerError) as e:
        await probe.call("shutdown_if_idle")
    assert e.value.code == "busy" and W("newer:1@h") in e.value.message
    await probe.close()
    await other.close()
    broker.stop()
    await old


# --- a broker that accepted a stop is gone by STOP_DEADLINE_S, whatever else happens --------------------------------

_STUCK = """
import asyncio, sys
from fpgas_online_mcp import broker as b, paths

br = b.Broker()
br.version = "0.0.1"
mode = sys.argv[1]
if mode == "stop raises":
    def stop():
        raise RuntimeError("stop() made to raise")
    br.stop = stop
elif mode == "answer blocks":  # an answer far larger than the socket buffer, to a stopper that never reads it
    real = br._handlers["shutdown_if_idle"]
    async def shutdown(args, conn):
        return {**(await real(args, conn)), "pad": "x" * (64 << 20)}
    br.register("shutdown_if_idle", shutdown)
print("serving", flush=True)
asyncio.run(b.serve(paths.runtime_dir() / b.SOCK_NAME, br))
"""


def _stuck_broker(env, mode):
    script = env / "stuck_broker.py"
    script.write_text(_STUCK)
    proc = subprocess.Popen([sys.executable, str(script), mode], stdout=subprocess.PIPE, text=True)
    assert proc.stdout.readline().strip() == "serving"
    return proc


def test_the_stop_deadline_is_below_the_replacing_clients_wait():
    from fpgas_online_mcp import broker as b

    assert b.STOP_DEADLINE_S + 1 < client.STOP_TIMEOUT_S


async def test_a_stop_whose_stop_call_raises_still_ends_the_process_by_the_deadline(env):
    """The replacing client is answered, then the broker's stop() raises: the deadline removes the socket and ends
    the process, and the replacing client starts its own broker and gets its answer."""
    from fpgas_online_mcp import broker as b

    proc = _stuck_broker(env, "stop raises")
    sock = paths.runtime_dir() / SOCK_NAME
    await _wait_for_sock(sock)
    try:
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        c = await asyncio.wait_for(client.connect("new:1@h"), timeout=client.STOP_TIMEOUT_S + client.START_TIMEOUT_S)
        assert proc.wait(timeout=1) == b.EXIT_STUCK
        assert loop.time() - t0 < client.STOP_TIMEOUT_S + 3  # the deadline, then a fresh start
        info = await c.call("ping")
        assert info["version"] == __version__ and info["pid"] != proc.pid
        await c.close()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


async def test_a_stop_whose_answer_never_leaves_still_ends_the_process_by_the_deadline(env):
    """The stopper stays connected and never reads; the answer's send blocks. A client arriving meanwhile is not
    answered (the broker runs nothing once stopping): it waits for the process to go and starts the next broker."""
    from fpgas_online_mcp import broker as b

    proc = _stuck_broker(env, "answer blocks")
    sock = paths.runtime_dir() / SOCK_NAME
    await _wait_for_sock(sock)
    reader, writer = await asyncio.open_unix_connection(str(sock))
    try:
        writer.write(b'{"id": 1, "op": "shutdown_if_idle", "args": {}}\n')
        await writer.drain()  # and never read the answer
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        await asyncio.sleep(0.5)
        assert proc.poll() is None  # stuck in the send
        c = await asyncio.wait_for(client.connect("next:1@h"), timeout=client.STOP_TIMEOUT_S + client.START_TIMEOUT_S)
        assert proc.wait(timeout=1) == b.EXIT_STUCK
        assert loop.time() - t0 < b.STOP_DEADLINE_S + 2
        info = await c.call("ping")
        assert info["version"] == __version__ and info["pid"] != proc.pid
        await c.close()
    finally:
        writer.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait()
