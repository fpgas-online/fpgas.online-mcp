"""Client side of the broker protocol, including start-up of the broker on demand."""

import asyncio
import contextlib
import fcntl
import itertools
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .paths import PathTooLong, runtime_dir, state_dir
from .protocol import MAX_LINE, PROTOCOL, BrokerError, decode, encode

__all__ = ["BrokerClient", "BrokerError", "connect", "ignored_option", "version_tuple"]

# How long a new broker may take to answer. A loaded machine needs much longer than an idle one (over 5 s
# was seen at a load of 38); a broker that died is noticed at once, so a long limit costs a failure nothing.
START_TIMEOUT_S = 30.0
STOP_TIMEOUT_S = 5.0
POLL_S = 0.05
# The longest a client waits for the start-up lock. Its holder keeps it for at most a replacement: up to STOP_TIMEOUT_S
# for the old broker's socket to go, then up to START_TIMEOUT_S for its own broker to answer; 5 s more is margin. A
# holder that keeps it longer is hung (a dead one frees it: the kernel releases a flock), and waiting on would stop
# every client of this user, so the wait fails instead, naming the lock.
LOCK_TIMEOUT_S = STOP_TIMEOUT_S + START_TIMEOUT_S + 5.0


class BrokerClient:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, holder: str):
        self._reader = reader
        self._writer = writer
        self.holder = holder
        self._ids = itertools.count(1)
        self._lock = asyncio.Lock()
        self._broken = False
        self.broker_version: str | None = None  # set by connect()
        self.broker_protocol: int | None = None  # set by connect()

    @property
    def broken(self) -> bool:
        """True once a call failed mid-way; the connection is closed and must not be reused."""
        return self._broken

    async def call(self, op: str, **args: Any) -> Any:
        async with self._lock:
            if self._broken:
                raise BrokerError("disconnected", "the connection to the broker was dropped")
            req_id = next(self._ids)
            req = {
                "id": req_id,
                "op": op,
                "args": args,
                "version": __version__,
                "holder": self.holder,
            }
            try:
                self._writer.write(encode(req))
                await self._writer.drain()
                while True:
                    line = await self._reader.readline()
                    if not line:
                        raise BrokerError("disconnected", "the broker closed the connection")
                    resp = decode(line)
                    if resp.get("id") in (req_id, None):
                        break  # skip replies to earlier abandoned requests
            except BaseException as e:
                # Cancelled or failed mid-call: replies could now pair with the wrong request.
                self._broken = True
                self._writer.close()
                if isinstance(e, OSError):  # the broker had closed the connection (ConnectionResetError on the write)
                    raise BrokerError("disconnected", f"the connection to the broker was lost ({e})") from e
                raise
        if resp.get("ok"):
            return resp.get("result")
        err = resp.get("error") or {}
        raise BrokerError(err.get("code", "internal"), err.get("message", ""))

    async def close(self) -> None:
        self._writer.close()
        with contextlib.suppress(ConnectionError):
            await self._writer.wait_closed()


def ignored_option(op: str, args: dict, result: Any) -> str | None:
    """A warning when the broker ignored allow_unoffered, or switch_ports' unregistered, else None.

    The option is optional on the wire (no protocol bump): a client sends it only when it is on, and a
    broker that knows it says "allow_unoffered": true in its board_status and claim_board results. A
    broker from before the option ignores unknown arguments, so its result lacks that key.
    """
    if not isinstance(result, dict):
        return None
    stated = args.get("own_upload_ages") is not None or args.get("own_upload_windows") is not None
    if op == "power_cycle" and stated and "own_upload" not in result:
        return (
            "the running broker is older than the own_upload option and ignored it, so its in-use check used the "
            "older rule for ~/Uploads; ask the user to restart the older fpgas-online sessions"
        )
    if op == "switch_ports" and args.get("unregistered") and "unregistered" not in result.get("columns", []):
        return (
            "the running broker is older than the unregistered option and ignored it, so these are all the ports; ask "
            "the user to restart the older fpgas-online sessions"
        )
    if not args.get("allow_unoffered") or "allow_unoffered" in result:
        return None
    text = "the running broker is older than the allow_unoffered option and ignored allow_unoffered"
    if op == "claim_board":
        claim_id = result.get("claim_id")
        text = (
            f"release_board {claim_id}: {text}, so this claim was taken without it and connect and run cannot "
            "reach a Pi the site does not offer; ask the user to restart the older fpgas-online sessions (a newer "
            "broker takes over once the old one is idle)"
        )
    return text


def _sock_path() -> Path:
    return runtime_dir() / "broker.sock"


async def _open(holder: str) -> BrokerClient | None:
    try:
        reader, writer = await asyncio.open_unix_connection(str(_sock_path()), limit=MAX_LINE)
    except (FileNotFoundError, ConnectionRefusedError):
        return None
    return BrokerClient(reader, writer, holder)


# Run by an intermediate process so the broker is reparented to init: the caller keeps no
# Popen handle (no ResourceWarning) and never gets a zombie when the broker exits. It prints the
# broker's pid; the broker's own output goes to the log (stderr), so it does not hold the pipe open.
_DETACH = (
    "import os, subprocess, sys\n"
    "p = subprocess.Popen([sys.executable, '-m', 'fpgas_online_mcp.broker'],"
    " stdin=subprocess.DEVNULL, stdout=sys.stderr, start_new_session=True, cwd='/')\n"
    "print(p.pid, flush=True)\n"
    "os._exit(0)\n"
)


def _spawn() -> int:
    """Start a detached broker; returns its pid."""
    log_path = state_dir() / "broker.log"
    try:
        with open(log_path, "ab") as log:
            started = subprocess.run(
                [sys.executable, "-c", _DETACH],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=log,
                cwd="/",
                check=True,
                text=True,
            )
    except subprocess.CalledProcessError as e:
        raise BrokerError("start_failed", f"could not start the broker (exit {e.returncode}); see {log_path}") from e
    try:
        return int(started.stdout.split()[-1])  # the last word: the interpreter's start-up may print too
    except (IndexError, ValueError) as e:
        raise BrokerError("start_failed", f"the broker's start gave no process id; see {log_path}") from e


def _running(pid: int) -> bool:
    """Whether the process runs. A zombie does not: in a container nobody may collect a dead broker."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except (
        FileNotFoundError,
        ProcessLookupError,
    ):  # gone since, or a system without /proc, where the signal is all there is
        return not Path("/proc/self/stat").exists()
    return stat.rpartition(")")[2].split()[0] != "Z"


@contextlib.asynccontextmanager
async def _start_lock(wait: bool = True):
    """The start-up lock (`broker.lock`): whoever holds it may start a broker, and nobody else may. A flock, so the
    kernel frees it when its holder dies. Yields whether it is held: always with `wait`; without, only if it was free
    at once."""
    lock_fd = os.open(runtime_dir() / "broker.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        held = True
        deadline = asyncio.get_running_loop().time() + LOCK_TIMEOUT_S
        while True:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not wait:
                    held = False
                    break
                if asyncio.get_running_loop().time() >= deadline:
                    raise BrokerError(
                        "start_failed",
                        f"another process has held the broker's start-up lock ({runtime_dir() / 'broker.lock'}) for "
                        f"over {LOCK_TIMEOUT_S:.0f} s, longer than any start takes; it may be hung. Tell the user",
                    ) from None
                await asyncio.sleep(POLL_S)
        yield held
    finally:
        os.close(lock_fd)


async def _start(holder: str) -> BrokerClient:
    """Under the start-up lock: connect to a broker another client started, or start one."""
    async with _start_lock():
        return await _start_locked(holder)


async def _start_locked(holder: str) -> BrokerClient:
    """Connect to a broker another client started, or start one. The caller holds the start-up lock."""
    client = await _open(holder)
    if client is not None:
        return client
    _sock_path().unlink(missing_ok=True)
    pid = _spawn()
    deadline = asyncio.get_running_loop().time() + START_TIMEOUT_S
    while asyncio.get_running_loop().time() < deadline:
        alive = _running(pid)  # before the connect: a broker that answers and then exits is not "died"
        client = await _open(holder)
        if client is not None:
            with contextlib.suppress(BrokerError):
                await client.call("ping")
                return client
            await client.close()
        elif not alive:
            raise BrokerError("start_failed", f"the broker exited while starting; see {state_dir() / 'broker.log'}")
        await asyncio.sleep(POLL_S)
    raise BrokerError(
        "start_failed",
        f"the broker did not start within {START_TIMEOUT_S:.0f}s; see {state_dir() / 'broker.log'}",
    )


async def _wait_gone() -> None:
    deadline = asyncio.get_running_loop().time() + STOP_TIMEOUT_S
    while _sock_path().exists() and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(POLL_S)


def version_tuple(version: str) -> tuple[int, ...]:
    """'0.10.2' -> (0, 10, 2); each part counts by its leading digits ('1rc2' -> 1, 'dev' -> 0)."""
    parts = []
    for part in version.split("."):
        digits = len(part) - len(part.lstrip("0123456789"))
        parts.append(int(part[:digits]) if digits else 0)
    return tuple(parts)


async def _identify(client: BrokerClient) -> BrokerClient:
    info = await client.call("ping")
    client.broker_version = str(info["version"])
    client.broker_protocol = int(info.get("protocol", 1))  # brokers before the field speak protocol 1
    return client


def _protocol_error(client: BrokerClient) -> BrokerError:
    return BrokerError(
        "protocol",
        f"the running broker is version {client.broker_version} (protocol {client.broker_protocol}) but this "
        f"client is {__version__} (protocol {PROTOCOL}); they cannot talk to each other. Update or restart "
        "the older fpgas-online sessions, or wait until the broker is idle",
    )


async def connect(holder: str, spawn: bool = True) -> BrokerClient:
    """Connect to the broker, starting it if needed.

    A client newer than the broker asks it to stop when it is idle (no claims, no other clients, no
    other requests) and starts its own; when the broker is busy, or not older, the client uses it as
    long as both speak the same protocol. Versions are compared as tuples of ints, so two versions
    never take turns replacing each other's broker.

    With spawn=False nothing is started or stopped; `client.broker_version` says what is running.
    """
    try:
        runtime_dir()  # a too-long socket path is reported here, not as "the broker did not start"
    except PathTooLong as e:
        raise BrokerError("path_too_long", str(e)) from e
    client = await _open(holder)
    if client is not None:
        try:
            await _identify(client)
        except BrokerError as e:
            if e.code != "disconnected" or not spawn:
                raise
            # A broker that accepted a stop answers nothing more (broker.Broker.stopping) and exits within its
            # STOP_DEADLINE_S: wait for it to go, then find or start the next one.
            await client.close()
            await _wait_gone()
            client = None
    if client is None:
        if not spawn:
            raise BrokerError("not_running", "the broker is not running")
        client = await _identify(await _start(holder))
    if not spawn:
        return client  # without spawn a client never shuts a broker down (the CLI inspects/stops it)
    if version_tuple(__version__) > version_tuple(client.broker_version):
        # The start-up lock is held from the request to stop until our own broker answers: a client that finds no
        # broker in between waits for it and then finds ours, so an older one cannot start its own there (issue 63).
        # Taken only if free at once: while another client holds it (starting or replacing a broker), our open
        # connection makes its replacement busy anyway, so we keep the older broker rather than wait on a holder.
        async with _start_lock(wait=False) as held:
            if held:
                try:
                    await client.call("shutdown_if_idle")
                except BrokerError as e:
                    if e.code != "busy":
                        await client.close()
                        raise
                    # Busy: keep using the older broker; it restarts when it is idle and someone newer connects.
                else:
                    await client.close()
                    await _wait_gone()
                    client = await _identify(await _start_locked(holder))
    if client.broker_protocol != PROTOCOL:
        await client.close()
        raise _protocol_error(client)
    return client
