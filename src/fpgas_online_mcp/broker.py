"""The per-user broker: one process serving every MCP front end and the CLI over a Unix socket."""

import asyncio
import contextlib
import logging
import os
import re
import signal
import socket
import struct
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import __version__, config
from .paths import cache_dir, runtime_dir, state_dir
from .protocol import MAX_LINE, PROTOCOL, BrokerError, decode, encode, error_response
from .untrusted import wrap_untrusted

SOCK_NAME = "broker.sock"
# A connection with nothing in flight for this long does not keep the broker from being replaced (issue 63): a session
# that stopped calling would otherwise hold an older broker for ever. Front ends from 0.0.299 close such a connection
# themselves at the same age (mcp_server.IDLE_CLOSE_S); older ones keep it open, and a replacement closes it.
IDLE_CONN_S = 60.0
_VERSION = re.compile(r"[0-9][0-9A-Za-z.+-]{0,39}")
# Once shutdown_if_idle is accepted the broker runs nothing more, so it must also be gone soon, whatever else happens
# (its answer's send blocks, stop() raises, its loop hangs): otherwise every session's tools are down until it exits.
# A timer thread, armed at the acceptance and independent of the event loop, removes the socket and ends the process
# at STOP_DEADLINE_S. The replacing client waits up to client.STOP_TIMEOUT_S (5 s) for the socket to go before it
# starts its own broker, so the deadline is below it with 2 s to spare; a normal stop takes milliseconds.
STOP_DEADLINE_S = 3.0
EXIT_STUCK = 70  # the exit status of a stop that missed its deadline (EX_SOFTWARE)
log = logging.getLogger("fpgas_online_mcp.broker")


@dataclass(eq=False)
class Conn:
    """One connected client. `holder` is set by the first request that carries one.

    `closed()` is true once the client has hung up (EOF seen): a client that cancels a call closes
    its connection, so a long handler can check this before it commits anything.

    `version` is the one its requests carry; `in_flight` and `last_active` (the broker's clock at connect and at the
    end of each request) decide whether it keeps the broker from being replaced.
    """

    holder: str | None = None
    closed: Callable[[], bool] = lambda: False
    version: str | None = None
    in_flight: int = 0
    last_active: float = 0.0


Handler = Callable[[dict, Conn], Awaitable[Any]]


class Broker:
    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        active_claims: Callable[[], int] = lambda: 0,
        idle_conn_s: float = IDLE_CONN_S,
        stop_deadline_s: float = STOP_DEADLINE_S,
    ) -> None:
        self.clock = clock
        self.active_claims = active_claims
        self.idle_conn_s = idle_conn_s
        self.stop_deadline_s = stop_deadline_s
        self.sock: tuple[Path, tuple[int, int]] | None = None  # set by serve: the socket and its (dev, inode)
        self._deadline: threading.Timer | None = None
        self.version = __version__
        self.protocol = PROTOCOL
        self.conns: set[Conn] = set()  # connected clients
        self.in_flight = 0  # requests being handled
        self.started = time.time()
        self.on_connect: Callable[[Conn], None] | None = None
        self.on_disconnect: Callable[[Conn], None] | None = None
        self._handlers: dict[str, Handler] = {}
        self._stop = asyncio.Event()
        self._stop_after_response = False
        self._stopper: Conn | None = None  # the connection whose shutdown_if_idle was accepted
        self.register("ping", self._ping)
        self.register("shutdown_if_idle", self._shutdown_if_idle)
        self.register("connections", self._connections)

    def register(self, op: str, handler: Handler) -> None:
        self._handlers[op] = handler

    def stop(self) -> None:
        self._stop.set()

    @property
    def stopping(self) -> bool:
        """Set from the moment shutdown_if_idle accepts: no request is run after it."""
        return self._stop_after_response or self._stop.is_set()

    def keeps_busy(self, conn: Conn) -> bool:
        """A call running on it, or one ended (or the connection made) less than idle_conn_s ago."""
        return conn.in_flight > 0 or self.clock() - conn.last_active < self.idle_conn_s

    @staticmethod
    def _who(conn: Conn) -> tuple[str | None, str | None]:
        """Holder and version as the client gave them: its own words, wrapped as untrusted (a version only if it is
        not of a version's form)."""
        holder = wrap_untrusted(conn.holder) if conn.holder else None
        version = conn.version
        if version is not None and not _VERSION.fullmatch(version):
            version = wrap_untrusted(version)
        return holder, version

    def _named(self, conn: Conn) -> str:
        holder, version = self._who(conn)
        return f"{holder or 'a client that gave no holder'} (version {version or 'not given'})"

    async def _ping(self, args: dict, conn: Conn) -> dict:
        # the handshake must never depend on the config: any failure is said, not raised
        try:
            config_file: str | None = str(config.path())
        except Exception:  # noqa: BLE001
            config_file = None
        try:
            last_activity: int | str = config.last_activity_s()
        except Exception as e:  # noqa: BLE001 - said, not hidden: every in-use check says unknown until fixed
            last_activity = str(e) or type(e).__name__
        return {
            "version": self.version,
            "protocol": self.protocol,
            "pid": os.getpid(),
            "started": self.started,
            "last_activity_s": last_activity,
            "config_file": config_file,
        }

    async def _shutdown_if_idle(self, args: dict, conn: Conn) -> dict:
        """Stop after replying, unless claims exist, or another client has a call running or made one (or connected)
        in the last idle_conn_s. Other connections idle for longer are closed when the broker stops: a request that
        arrives on one from now on is never run (`stopping`), so its client sees only a lost connection."""
        if self.active_claims() > 0:
            raise BrokerError("busy", "the broker has active claims")
        running = sorted((self._named(c) for c in self.conns - {conn} if c.in_flight), key=str)
        recent = sorted(
            (self._named(c) for c in self.conns - {conn} if not c.in_flight and self.keeps_busy(c)), key=str
        )
        if running or recent:
            parts = []
            if running:
                parts.append(f"a call running for {', '.join(running)}")
            if recent:
                parts.append(f"a call in the last {self.idle_conn_s:.0f} s from {', '.join(recent)}")
            raise BrokerError("busy", f"other clients keep the broker busy: {'; '.join(parts)}")
        if self.in_flight > 1:  # this request is one of them
            raise BrokerError("busy", "the broker is handling other requests")
        self._stop_after_response = True
        self._stopper = conn
        if self.sock is not None:  # serving (serve sets it): a Broker driven without a socket has no process to end
            self._deadline = threading.Timer(self.stop_deadline_s, self._exit_stuck)
            self._deadline.daemon = True
            self._deadline.start()
        return {"stopping": True}

    def _exit_stuck(self) -> None:
        """The stop missed its deadline: remove our socket (so the next client starts a broker) and end the process."""
        try:
            log.error("the stop did not finish within %.0fs; exiting now", self.stop_deadline_s)
            for handler in logging.getLogger().handlers:
                handler.flush()
            if self.sock is not None:
                path, ours = self.sock
                with contextlib.suppress(OSError):
                    now = path.stat()
                    if (now.st_dev, now.st_ino) == ours:
                        path.unlink()
        finally:
            os._exit(EXIT_STUCK)

    async def _connections(self, args: dict, conn: Conn) -> dict:
        """Every connection as the broker knows it: the holder and version its client gave, and whether it keeps the
        broker from being replaced. Nothing else of a session."""
        rows = []
        for c in self.conns:
            holder, version = self._who(c)
            rows.append({"holder": holder, "version": version, "keeps_busy": self.keeps_busy(c), "this": c is conn})
        rows.sort(key=lambda r: (not r["this"], str(r["holder"]), str(r["version"])))
        return {"connections": rows, "idle_after_s": self.idle_conn_s}

    async def dispatch(self, request: dict, conn: Conn) -> dict:
        req_id = request.get("id")
        op = request.get("op")
        args = request.get("args", {})
        holder = request.get("holder")
        if conn.holder is None and isinstance(holder, str) and holder:
            conn.holder = holder
        version = request.get("version")
        if isinstance(version, str) and version:
            conn.version = version
        if not isinstance(op, str) or not isinstance(args, dict):
            return error_response(req_id, "bad_request", "need string op and object args")
        handler = self._handlers.get(op)
        if handler is None:
            return error_response(req_id, "unknown_op", f"unknown op {op!r}")
        self.in_flight += 1
        conn.in_flight += 1
        try:
            result = await handler(args, conn)
        except BrokerError as e:
            return error_response(req_id, e.code, e.message)
        except Exception:
            log.exception("handler for op %r failed", op)
            return error_response(req_id, "internal", "internal error; see the broker log")
        finally:
            self.in_flight -= 1
            conn.in_flight -= 1
            conn.last_active = self.clock()
        return {"id": req_id, "ok": True, "result": result}


def _peer_uid(writer: asyncio.StreamWriter) -> int | None:
    sock = writer.get_extra_info("socket")
    if sock is None:
        return None
    creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return struct.unpack("3i", creds)[1]


async def _serve_conn(
    broker: Broker,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    writers: set[asyncio.StreamWriter],
) -> None:
    if _peer_uid(writer) != os.getuid():
        writer.close()
        return
    conn = Conn(closed=reader.at_eof, last_active=broker.clock())
    writers.add(writer)
    broker.conns.add(conn)
    if broker.on_connect:
        broker.on_connect(conn)
    try:
        while True:
            try:
                line = await reader.readline()
            except ValueError:  # line longer than the stream limit
                writer.write(encode(error_response(None, "bad_request", "request too long")))
                await writer.drain()
                return
            if not line:
                return
            if broker.stopping:  # shutdown_if_idle accepted: this request is not run, its client sees the close
                return
            conn.last_active = broker.clock()  # any request, also one answered bad_request or unknown_op
            try:
                response = await broker.dispatch(decode(line), conn)
            except BrokerError as e:
                response = error_response(None, e.code, e.message)
            writer.write(encode(response))
            await writer.drain()
            if broker._stop_after_response:
                broker.stop()
                return
    except (ConnectionError, asyncio.IncompleteReadError):
        pass
    finally:
        if broker._stopper is conn:  # its shutdown was accepted: stop, even if it hung up before its answer
            broker.stop()
        writers.discard(writer)
        broker.conns.discard(conn)
        if broker.on_disconnect:
            broker.on_disconnect(conn)
        writer.close()


def _is_live(path: Path) -> bool:
    s = socket.socket(socket.AF_UNIX)
    try:
        s.connect(str(path))
    except OSError:
        return False
    finally:
        s.close()
    return True


async def serve(sock_path: Path, broker: Broker, idle_exit_s: float = 1800) -> None:
    """Serve until shutdown_if_idle, stop(), or idle_exit_s with no clients and no claims."""
    if sock_path.exists():
        if _is_live(sock_path):
            raise SystemExit(f"another broker is already serving {sock_path}")
        sock_path.unlink()
    writers: set[asyncio.StreamWriter] = set()
    old_umask = os.umask(0o177)
    try:
        server = await asyncio.start_unix_server(
            lambda r, w: _serve_conn(broker, r, w, writers), path=str(sock_path), limit=MAX_LINE
        )
    finally:
        os.umask(old_umask)
    sock_path.chmod(0o600)
    st = sock_path.stat()
    ours = (st.st_dev, st.st_ino)
    broker.sock = (sock_path, ours)
    idle_since = broker.clock()
    poll = min(idle_exit_s / 4, 1.0)
    try:
        while not broker._stop.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(broker._stop.wait(), timeout=poll)
            if writers or broker.active_claims() > 0:
                idle_since = broker.clock()
            elif broker.clock() - idle_since >= idle_exit_s:
                log.info("idle for %.0fs, exiting", idle_exit_s)
                break
    finally:
        server.close()
        for w in list(writers):
            w.close()
        # A successor may already have replaced the socket; only remove our own.
        with contextlib.suppress(FileNotFoundError):
            now = sock_path.stat()
            if (now.st_dev, now.st_ino) == ours:
                sock_path.unlink()
        try:
            await server.wait_closed()
        finally:  # stopped in time, or this task cancelled (a broker in a test process must not end it later)
            if broker._deadline is not None:
                broker._deadline.cancel()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    async def run() -> None:
        from .cache import Cache
        from .claims import ClaimStore
        from .ops import State, register
        from .sites import SiteClient, new_http_client
        from .ssh import SshManager

        http = new_http_client()
        sites = SiteClient(http, Cache(cache_dir()))
        claims = ClaimStore(state_dir())
        broker = Broker(active_claims=claims.active_count)
        register(broker, State(sites, claims, SshManager(sites)))
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, broker.stop)
        try:
            await serve(runtime_dir() / SOCK_NAME, broker)
        finally:
            await http.aclose()

    asyncio.run(run())


if __name__ == "__main__":
    main()
