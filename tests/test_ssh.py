"""SshManager against a fake ssh binary."""

import asyncio
import contextlib
import json
import logging
import os
import shlex
import shutil
import signal
import stat
import time
import uuid
from pathlib import Path

import pytest
from tmpdir import TEST_TMP

from fpgas_online_mcp import ssh as ssh_mod
from fpgas_online_mcp.boards import BoardId, ssh_port
from fpgas_online_mcp.paths import PathTooLong
from fpgas_online_mcp.sites import BoardPage, SiteError
from fpgas_online_mcp.ssh import PortMismatch, SshManager, wrap_untrusted

SECRET = "s3cr3tpw"
HERE = Path(__file__).parent
TMP = TEST_TMP


class FakeSites:
    def __init__(self):
        self.calls = 0
        self.port: int | None = None  # None: the port the name gives
        self.missing: dict[str, int | None] = {}  # host name -> the SiteError status its page fails with
        self.site_password_calls = 0

    async def board_page(self, site, name):
        self.calls += 1
        if name in self.missing:
            raise SiteError(f"{site}: HTTP {self.missing[name]} for /fpgas/{name}.html", status=self.missing[name])
        return BoardPage(password=SECRET, ssh_port=self.port or ssh_port(site, name))

    async def site_password(self, site):
        self.site_password_calls += 1
        return SECRET


@pytest.fixture
def env(monkeypatch):
    TMP.mkdir(exist_ok=True)
    base = TMP / f"ssh-{uuid.uuid4().hex[:6]}"
    cfg, run, bindir = base / "c", base / "r", base / "bin"
    for d in (cfg, run, bindir):
        d.mkdir(parents=True, mode=0o700)
    fake = bindir / "ssh"
    shutil.copy(HERE / "fake_ssh.py", fake)
    fake.chmod(0o755)
    log = base / "log"
    monkeypatch.setenv("FAKE_SSH_LOG", str(log))
    monkeypatch.setenv("FAKE_SSH_STATE", str(base / "state"))
    sites = FakeSites()
    mgr = SshManager(sites, ssh_bin=str(fake), config_dir=cfg, runtime_dir=run, check_paths=False)
    yield mgr, sites, cfg, log
    for child in base.glob("state.*.child"):  # the fake's daemonised "master" process
        with contextlib.suppress(ValueError, ProcessLookupError):
            os.kill(int(child.read_text()), signal.SIGKILL)
    shutil.rmtree(base, ignore_errors=True)


def entries(log):
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


BOARD = BoardId("welland", "pi-sw1-p2")


async def test_ensure_master_writes_config_and_files(env):
    mgr, sites, cfg, log = env
    info = await mgr.ensure_master(BOARD)
    assert info.alias == "fpgas-welland-pi-sw1-p2" == mgr.alias(BOARD)
    text = (cfg / "ssh_config").read_text()
    for want in (
        "Host fpgas-welland-pi-sw1-p2",
        "HostName welland.fpgas.online",
        "Port 10222",
        "User pi",
        "ControlMaster auto",
        "ControlPersist 30m",
        "StrictHostKeyChecking accept-new",
        f'UserKnownHostsFile "{cfg}/known_hosts"',
        f'ControlPath "{cfg.parent}/r/cm-%C"',
        "BatchMode no",
        "PreferredAuthentications password,keyboard-interactive",
        "NumberOfPasswordPrompts 1",
        "ServerAliveInterval 30",
        "ConnectTimeout 5",
        "ClearAllForwardings yes",
        "RequestTTY no",
    ):
        assert want in text
    assert "HashKnownHosts yes" not in text
    assert SECRET not in text
    assert stat.S_IMODE((cfg / "ssh_config").stat().st_mode) == 0o600
    assert stat.S_IMODE((cfg / "welland.pw").stat().st_mode) == 0o600
    assert (cfg / "welland.pw").read_text() == SECRET
    assert stat.S_IMODE((cfg / "askpass").stat().st_mode) == 0o700
    assert info.ssh_line.startswith(f"ssh -F {cfg}/ssh_config fpgas-welland-pi-sw1-p2 ")
    assert info.scp_line.startswith(f"scp -F {cfg}/ssh_config ")
    assert info.include_line == f'Include "{cfg}/ssh_config"'
    start = [e for e in entries(log) if "-MNf" in e["argv"]]
    assert len(start) == 1 and start[0]["askpass_set"] and start[0]["askpass_exists"]
    assert start[0]["askpass_require"] == "force"


async def test_ensure_master_idempotent(env):
    mgr, sites, cfg, log = env
    await mgr.ensure_master(BOARD)
    n = len(entries(log))
    await mgr.ensure_master(BOARD)
    new = entries(log)[n:]
    assert len(new) == 1 and "check" in new[0]["argv"]
    assert sites.calls == 1


async def test_concurrent_ensure_starts_one_master(env):
    mgr, sites, cfg, log = env
    await asyncio.gather(*(mgr.ensure_master(BOARD) for _ in range(4)))
    assert sum("-MNf" in e["argv"] for e in entries(log)) == 1


async def test_multiple_boards_in_one_config(env):
    mgr, sites, cfg, log = env
    await mgr.ensure_master(BOARD)
    await mgr.ensure_master(BoardId("ps1", "pi3"))
    text = (cfg / "ssh_config").read_text()
    assert text.count("Host fpgas-") == 2
    assert "HostName ps1.fpgas.online" in text and "Port 10322" in text
    assert (cfg / "ps1.pw").exists()


async def test_page_port_disagreeing_with_name_is_refused(env):
    mgr, sites, cfg, log = env
    sites.port = 10322  # another board's port on the page of pi-sw1-p2
    with pytest.raises(PortMismatch, match="10322.*10222"):
        await mgr.ensure_master(BOARD)
    with pytest.raises(PortMismatch):
        await mgr.run(BOARD, "true", 5)
    assert not any("-MNf" in e["argv"] for e in entries(log))
    assert not (cfg / "ssh_config").exists()


async def test_name_without_port_pattern_is_refused(env):
    mgr, sites, cfg, log = env
    with pytest.raises(PortMismatch, match="from its name"):
        await mgr.ensure_master(BoardId("welland", "oddhost"))
    assert sites.calls == 0


async def test_tinytapeout_has_no_ssh(env):
    mgr, *_ = env
    tt = BoardId("tinytapeout", "tt06")
    with pytest.raises(ValueError, match="no ssh"):
        await mgr.ensure_master(tt)
    with pytest.raises(ValueError, match="no ssh"):
        await mgr.run(tt, "true", 5)


async def test_start_failure_is_clear_and_scrubbed(env, monkeypatch):
    mgr, *_ = env
    monkeypatch.setenv("FAKE_SSH_FAIL_START", f"Permission denied {SECRET}")
    with pytest.raises(RuntimeError) as exc:
        await mgr.ensure_master(BOARD)
    assert "Permission denied" in str(exc.value)
    assert SECRET not in str(exc.value)


async def test_check_and_exit(env):
    mgr, *_ = env
    assert await mgr.check(BOARD) is False
    await mgr.exit(BOARD)  # not running: not an error
    await mgr.ensure_master(BOARD)
    assert await mgr.check(BOARD) is True
    await mgr.exit(BOARD)
    assert await mgr.check(BOARD) is False


async def test_run_basic(env):
    mgr, sites, cfg, log = env
    r = await mgr.run(BOARD, "echo out; echo err >&2; exit 3", 10)
    assert r.exit_status == 3 and not r.timed_out and not r.truncated
    assert r.output == "out\nerr\n"
    run = [e for e in entries(log) if "--" in e["argv"]][0]
    assert "BatchMode=yes" in run["argv"]
    assert not run["askpass_set"]


async def test_run_truncates_head_and_tail(env):
    mgr, *_ = env
    r = await mgr.run(BOARD, "python3 -c \"print('A'*5000 + 'B'*5000, end='')\"", 20)
    assert r.truncated
    assert r.output.startswith("A" * 4096 + "\n[")
    assert "1808 bytes omitted" in r.output
    assert r.output.endswith("]\n" + "B" * 4096)


async def test_run_cleans_output(env):
    mgr, *_ = env
    r = await mgr.run(BOARD, r"printf 'a\033[31mred\033[0m\033]0;title\007\033c b\200\001\tc\n'", 10)
    assert r.output == "ared b�\tc\n"


async def test_run_timeout_kills(env):
    mgr, sites, cfg, log = env
    t = time.monotonic()
    pidfile = cfg.parent / "sleep.pid"
    r = await mgr.run(BOARD, f"echo started; sleep 30 & echo $! > {pidfile}; wait", 1)
    assert time.monotonic() - t < 5  # the host's timeout fired, not the local backstop
    assert r.timed_out and r.remote_stopped and r.exit_status in (124, 137)
    assert "started" in r.output
    pid = int(pidfile.read_text())
    for _ in range(40):  # the whole process group is gone
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        await asyncio.sleep(0.05)
    else:
        pytest.fail("remote sleep survived the timeout")


def open_pipes():
    """The pipes this process has open."""
    links = []
    for fd in os.listdir("/proc/self/fd"):
        with contextlib.suppress(FileNotFoundError):  # the fd of the listing itself
            links.append(os.readlink(f"/proc/self/fd/{fd}"))
    return sorted(link for link in links if link.startswith("pipe:"))


async def test_output_is_kept_when_a_left_over_process_holds_the_pipe(env, monkeypatch):
    mgr, sites, cfg, log = env
    monkeypatch.setattr(ssh_mod, "GRACE_S", 0.5)
    pidfile = cfg.parent / "left.pid"
    before = open_pipes()
    r = await mgr.run(BOARD, f"echo kept; setsid sleep 20 & echo $! > {pidfile}; exit 3", 10)
    await asyncio.sleep(0.05)  # a transport closes its file in the loop's next turn
    assert open_pipes() == before  # nothing stays open for as long as the left-over process lives
    os.kill(int(pidfile.read_text()), signal.SIGKILL)
    assert (r.output, r.exit_status, r.timed_out) == ("kept\n", 3, False)


@pytest.mark.parametrize(
    "command, code",
    [
        ("exec sleep 3", -signal.SIGKILL),  # cancelled while it runs
        ("setsid sleep 3 &", 0),  # it ended, and the output is still held open
    ],
)
async def test_a_cancelled_run_leaves_no_process_and_no_pipe(env, monkeypatch, command, code):
    """The local ssh is stopped (the command on the host has its own time limit)."""
    procs = []
    spawn = asyncio.create_subprocess_exec

    async def spy(*a, **kw):
        procs.append(await spawn(*a, **kw))
        return procs[-1]

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    mgr, sites, cfg, log = env
    before = open_pipes()
    pidfile = cfg.parent / "run.pid"
    t = asyncio.create_task(mgr.run(BOARD, f"echo $$ > {pidfile}; {command}", 30))
    async with asyncio.timeout(5):
        while not (pidfile.exists() and pidfile.read_text().strip()):
            await asyncio.sleep(0.02)
    if code == 0:
        async with asyncio.timeout(5):
            await procs[-1].wait()
        await asyncio.sleep(0.05)
    assert not t.done()
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    async with asyncio.timeout(5):
        await procs[-1].wait()
    assert procs[-1].returncode == code
    await asyncio.sleep(0.05)
    assert open_pipes() == before


async def test_run_wraps_command_in_remote_timeout(env):
    mgr, sites, cfg, log = env
    r = await mgr.run(BOARD, "echo 'it''s'; exit 124", 7)  # a command's own 124 is not a timeout
    assert r.output == "its\n" and r.exit_status == 124 and not r.timed_out and not r.remote_stopped
    argv = [e["argv"] for e in entries(log) if "--" in e["argv"]][-1]
    assert argv[-1] == 'timeout -k 5 7 "${SHELL:-sh}" -c -- ' + shlex.quote("echo 'it''s'; exit 124")


async def test_run_uses_the_login_shell(env, monkeypatch):
    mgr, *_ = env
    monkeypatch.setenv("SHELL", "/bin/bash")
    r = await mgr.run(BOARD, "[[ 1 == 1 ]] && echo ok", 10)
    assert r.exit_status == 0 and r.output == "ok\n"


async def test_run_command_starting_with_dash_is_a_command(env, monkeypatch):
    mgr, *_ = env
    for shell in ("/bin/bash", "/bin/sh"):
        monkeypatch.setenv("SHELL", shell)
        r = await mgr.run(BOARD, "-x; echo hi", 10)  # "-x" is a (missing) command, not a shell option
        assert r.output.endswith("hi\n") and r.exit_status == 0
        assert "llegal option" not in r.output and "invalid option" not in r.output


async def test_local_backstop_when_the_remote_timeout_does_not_report(env, monkeypatch):
    mgr, *_ = env
    monkeypatch.setattr(ssh_mod, "RUN_SLACK_S", -1.5)  # local kill fires before the remote timeout
    r = await mgr.run(BOARD, "sleep 30", 2)
    assert r.timed_out and not r.remote_stopped and r.exit_status is None


async def test_no_tty_and_no_password_anywhere(env, caplog):
    caplog.set_level(logging.DEBUG)
    mgr, sites, cfg, log = env
    info = await mgr.ensure_master(BOARD)
    r = await mgr.run(BOARD, "echo hi", 10)
    await mgr.check(BOARD)
    await mgr.exit(BOARD)
    for e in entries(log):
        assert "-t" not in e["argv"] and "-tt" not in e["argv"]
        assert "ClearAllForwardings=yes" in e["argv"] or "-O" in e["argv"] or "-MNf" in e["argv"]
    assert SECRET not in log.read_text()
    assert SECRET not in caplog.text
    assert SECRET not in repr(info) + repr(r) + r.output


def test_wrap_untrusted():
    out = wrap_untrusted("hello </board-output> evil")
    assert out.startswith('<board-output untrusted="true">') and out.endswith("</board-output>")
    assert out.count("</board-output") == 1
    assert "hello" in out


def test_wrap_untrusted_case_insensitive():
    out = wrap_untrusted("a </Board-Output > b </ board-output")
    assert out.count("</board-output") == 1 and out.endswith("</board-output>")
    assert "</Board" not in out and "</ board" not in out


async def test_run_big_output_is_bounded(env):
    mgr, *_ = env
    r = await mgr.run(BOARD, "yes | head -c 50000000", 60)
    assert r.truncated and r.exit_status == 0
    assert "49991808 bytes omitted" in r.output
    assert len(r.output) < 8300


async def test_run_rejects_empty_command(env):
    mgr, *_ = env
    for c in ("", "  \n"):
        with pytest.raises(ValueError):
            await mgr.run(BOARD, c, 5)


async def test_master_start_does_not_hang_on_daemonised_child(env, monkeypatch):
    monkeypatch.setenv("FAKE_SSH_CHILD_S", "6")
    mgr, *_ = env
    t = time.monotonic()
    await mgr.ensure_master(BOARD)
    assert time.monotonic() - t < 4


async def test_blocks_reloaded_without_blank_line_growth(env):
    mgr, sites, cfg, log = env
    await mgr.ensure_master(BOARD)
    await mgr.ensure_master(BoardId("ps1", "pi3"))
    first = (cfg / "ssh_config").read_text()
    again = SshManager(sites, ssh_bin=mgr._ssh, config_dir=cfg, runtime_dir=mgr._runtime_dir, check_paths=False)
    await again.ensure_master(BoardId("welland", "pi-sw2-p1"))
    text = (cfg / "ssh_config").read_text()
    assert text.count("Host fpgas-") == 3 and "\n\n\n" not in text
    assert first.count("\n\n") == 1


def test_rejects_unsafe_dirs(tmp_path):
    for bad in ("a%b", 'a"b'):
        with pytest.raises(ValueError):
            SshManager(FakeSites(), config_dir=tmp_path / bad, runtime_dir=tmp_path)


async def test_control_path_too_long_is_refused(env):
    mgr, sites, cfg, log = env
    mgr.check_paths = True
    mgr._runtime_dir = mgr._runtime_dir / ("d" * 100)  # too long wherever the checkout is
    with pytest.raises(PathTooLong, match="XDG_RUNTIME_DIR"):
        await mgr.ensure_master(BOARD)
    assert sites.calls == 0 and not entries(log)


# --- a Tiny Tapeout board's Pi, which the welland site does not list -------------------------------

TT_PI = BoardId("welland", "pi-sw2-p7")
TT_BOARD = BoardId("tinytapeout", "tt-de641070db746f27")


async def test_unlisted_pi_of_a_tt_board_uses_the_site_password(env, caplog):
    caplog.set_level(logging.DEBUG)
    mgr, sites, cfg, log = env
    sites.missing["pi-sw2-p7"] = 404
    info = await mgr.ensure_master(TT_PI, via=TT_BOARD)
    assert info.alias == "fpgas-welland-pi-sw2-p7" and sites.site_password_calls == 1
    text = (cfg / "ssh_config").read_text()
    assert "Host fpgas-welland-pi-sw2-p7" in text and "Port 20722" in text and SECRET not in text
    assert (cfg / "welland.pw").read_text() == SECRET
    r = await mgr.run(TT_PI, "echo on the pi", 10, via=TT_BOARD)
    assert r.exit_status == 0 and r.output == "on the pi\n"
    assert SECRET not in log.read_text() + caplog.text + repr(info) + repr(r)


async def test_unlisted_pi_without_via_stays_refused(env):
    mgr, sites, cfg, log = env
    sites.missing["pi-sw2-p7"] = 404
    with pytest.raises(SiteError, match="404"):
        await mgr.ensure_master(TT_PI)
    with pytest.raises(SiteError, match="404"):
        await mgr.run(TT_PI, "true", 5)
    assert sites.site_password_calls == 0 and not any("-MNf" in e["argv"] for e in entries(log))


@pytest.mark.parametrize("status", [500, None])
async def test_a_site_that_is_down_is_not_a_missing_page(env, status):
    mgr, sites, cfg, log = env
    sites.missing["pi-sw2-p7"] = status
    with pytest.raises(SiteError):
        await mgr.ensure_master(TT_PI, via=TT_BOARD)
    assert sites.site_password_calls == 0


async def test_listed_pi_with_via_still_reads_its_own_page(env):
    mgr, sites, cfg, log = env
    sites.port = 10322  # its own page disagrees with its name: still refused, even with via
    with pytest.raises(PortMismatch):
        await mgr.ensure_master(BoardId("welland", "pi-sw2-p33"), via=BoardId("tinytapeout", "fpga-1"))
    assert sites.site_password_calls == 0


# --- allow_unoffered: a welland Pi the site does not offer (its page is a 404) ------------------

UNOFFERED = BoardId("welland", "pi-sw2-p38")


async def test_unoffered_pi_with_the_option_uses_the_site_password(env, caplog):
    caplog.set_level(logging.DEBUG)
    mgr, sites, cfg, log = env
    sites.missing["pi-sw2-p38"] = 404
    info = await mgr.ensure_master(UNOFFERED, allow_unoffered=True)
    assert info.alias == "fpgas-welland-pi-sw2-p38" and sites.site_password_calls == 1
    text = (cfg / "ssh_config").read_text()
    assert "Port 23822" in text and SECRET not in text  # the port comes from the name
    r = await mgr.run(UNOFFERED, "echo up", 10, allow_unoffered=True)
    assert r.exit_status == 0 and r.output == "up\n"
    assert SECRET not in log.read_text() + caplog.text + repr(info) + repr(r)


async def test_unoffered_pi_without_the_option_stays_refused(env):
    mgr, sites, cfg, log = env
    sites.missing["pi-sw2-p38"] = 404
    for call in (mgr.ensure_master(UNOFFERED), mgr.run(UNOFFERED, "true", 5)):
        with pytest.raises(SiteError, match="404"):
            await call
    assert sites.site_password_calls == 0 and not any("-MNf" in e["argv"] for e in entries(log))


@pytest.mark.parametrize("status", [500, 403, None])
async def test_the_option_does_not_cover_other_page_errors(env, status):
    mgr, sites, cfg, log = env
    sites.missing["pi-sw2-p38"] = status
    with pytest.raises(SiteError):
        await mgr.ensure_master(UNOFFERED, allow_unoffered=True)
    assert sites.site_password_calls == 0


async def test_the_option_still_reads_an_offered_pis_own_page(env):
    mgr, sites, cfg, log = env
    sites.port = 10322  # its own page disagrees with its name: refused, option or not
    with pytest.raises(PortMismatch):
        await mgr.ensure_master(UNOFFERED, allow_unoffered=True)
    assert sites.site_password_calls == 0


async def test_the_option_keeps_the_password_masked_in_errors(env, monkeypatch):
    mgr, sites, cfg, log = env
    sites.missing["pi-sw2-p38"] = 404
    monkeypatch.setenv("FAKE_SSH_FAIL_START", f"Permission denied ({SECRET})")
    with pytest.raises(RuntimeError) as exc:
        await mgr.ensure_master(UNOFFERED, allow_unoffered=True)
    assert SECRET not in str(exc.value) and "***" in str(exc.value)
