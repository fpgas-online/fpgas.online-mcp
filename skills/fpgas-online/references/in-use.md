# Is someone using this board?

Boards are shared. The people on them are humans using the web terminal on the board page,
and other agents using ssh. Before you power-cycle (power.md), load a design or overwrite
files, check that nobody else is on the board, and **skip a board that is in use**.

Full docs: https://docs.fpgas.online/en/latest/user/index.html

**A login is not use.** An ssh connection can stay open with nothing running in it, so a
count of logins says little. Look for recent activity. The rule used below:

> Activity in the last **5 minutes (300 s)**: a key press in tmux, an ssh terminal in use, or
> a change in `~/Uploads`, means in use, and so does any command running for another login.
> Nothing like that means idle.

The 5 minutes is the script's one `win=300` value. The broker sets it from `last_activity` in
`~/.config/fpgas-online/config.toml` (default `"5m"`), so its checks may use another value;
`fpgas-online broker status` shows which.

Idle is not a promise: someone may be reading the screen or the camera. Tell the user which
board you are about to disturb.

## welland and ps1 (ssh hosts)

A person using the web terminal on a board page is a WebSSH session: an ssh login as `pi`
with a terminal. At both sites the login files (`~/.bash_profile` at welland, `~/.zprofile` at
ps1) put every interactive login into the shared tmux session `default` (through a session of its
own named `default-N`), so a human shows up as an ssh terminal plus a **tmux client**, and their shell runs under the
tmux server. An open web terminal reads `idle` after 5 minutes without a key press.

A login from a terminal program the Pi has no description of (setup-pi's zprofile names kitty,
foot, wezterm and ghostty), or with `TERM=dumb`, gets a plain bash outside the session, a direct child
of `sshd: pi@pts/N`. So does a person who logged in with `ssh -t pi@<board> plain`. `commands
running for other logins` lists that shell for as long as the login lasts, so it always reads
`in use`.

Your own non-interactive `ssh host cmd` runs without a terminal and never makes a tmux client. Never
use `ssh -t`/`-tt`, never `exit` a shared window, never run `tmux kill-server` or
`kill-session` (ssh.md says why).

One command shows everything: the in-use script, in the guide topic `in-use-script` (the page
in-use-script.md). Run it whole, and give it whole to somebody who asks how to check: a shorter
check of your own (`who`, a look at `ps`) misses people. Set up ssh first (ssh.md).

It reuses your master connection from ssh.md (the first call opens it). It prints these parts:

- `you: ...` is your own client address and source port as the host sees them
  (`$SSH_CONNECTION`).
- `other ssh connections` lists every established ssh connection **except yours**, matched
  on address **and** port. The port is what separates you from others when everyone shares
  one address (see limits). Entries in this list are not use by themselves. On `pi21` six
  old connections from the site gateway were listed with nothing running in them.
- `tmux clients` lists attached terminals with their idle seconds (the key-press clock of
  that client, `#{client_activity}`). A client with a key press under 300 s means in use.
  `tmux: no clients (...)` means tmux has no server running. On a Pi set up by
  fpgas.online-setup-pi that is so only before the first interactive login since boot: the
  shared session's help window then keeps the server running with no terminal attached, and
  an empty `tmux clients` list means no terminal is attached.
- `tmux windows running a program` lists tmux windows whose process has a child process (a
  command, a script, a backgrounded `job &`), or is itself not a shell (`zsh`, `bash`, `sh`)
  or the help window's `tail` (a build or capture someone started in the web terminal), and
  whose session had a key press in the last 300 s. Any line here means in use. A shell at its
  prompt has no child. The key-press time is the session's `#{session_activity}`: tmux moves
  it when someone presses a key in that session (or attaches to it, or creates it), not when a
  program writes output, so a redrawing `htop` does not keep it fresh; `tmux send-keys` does
  not move it either. A window whose session time tmux does not give counts as in use.
- `tmux windows running a program, idle` lists the same kind of window whose session had no
  key press for 300 s, with the minutes since the last one
  (`window pid 123 (minicom), no key press for 18 min: minicom ...`). Nobody is typing there,
  so it is not use, but the program is still running: tell the user which one your work would
  disturb.
- `ssh terminals` lists logins that have a terminal, with idle time from `who -u` (accurate
  to the minute; `old` counts as 999999 s; the script finds the idle field by its shape, so a
  different column layout is tolerated). A terminal that sshd has and `who` does not list
  shows `(not-in-who)`, with the idle time of the terminal itself. This covers a terminal
  that is not in tmux. tmux records its panes in `who` too; the pane of the help window that
  setup-pi makes after a boot (tmux lists it as that pane, still running its `tail`) is never typed
  into, so it is left out and named on a line `left out of ssh terminals, the help window
  (setup-pi):`. Every other pane stays.
- `newest change in ~/Uploads` is the age of the newest file, directory or deletion there
  (someone copying files or building). When it is under 300 s, `changes in ~/Uploads under 300 s
  (s ago):` lists the age of every such change, newest first (at most 20, then `and more`; `?`
  when it could not be read).
- Your own upload counts like anybody's. The check counts every `~/Uploads` change except those a
  caller states as its own: with the MCP tools, `power_cycle`'s `own_upload`, one window per change
  (an upload: its start and end, `date -Is` before and after; a delete: its time twice), inside your
  claim. One window is at most 120 s long. Several (an upload, then its delete) go as a list of up
  to 4, oldest first, not overlapping, together at most 120 s with 10 s counted for each after the
  first. Every listed change must fall inside one of the windows, 5 s either side, or none is taken
  as yours; a change between two of your windows is somebody else's. The answer states each window
  it used. By hand, compare the listed ages with your own.
- `commands running for other logins` lists processes started by another ssh login than
  yours (any command a second agent runs with `ssh host 'openFPGALoader ...'`, with `sudo`
  too, a serial capture, a build), with how long each has run. These need no terminal and write nothing to
  `~/Uploads`, so this is the only signal for them. tmux is skipped (counted above) and so
  is an `sftp-server` older than 5 minutes (an idle file-transfer session, such as the
  site's). Any command listed means in use, however long it has run.
- The verdict line: `in use` with one `active:` line per signal (a tmux key press, an ssh
  terminal or a `~/Uploads` change under 300 s, a tmux window running a program,
  or any command for another login), `unknown (treat as in use)` when the script could not
  check something, otherwise `idle`. What it could not check is on a line of its own:
  `missing tool on host: ...`, `tmux: unexpected: ...`, `could not check: ...` (a command
  failed), an `ssh terminals` line with `idle >= ? s` (nothing tells how long it is idle), or that it could not find your own login. Treat
  `unknown` like `in use`: ask the user.

The outputs below were measured before the script printed the `tmux windows running a
program, idle (no key press for 300 s):` line, which it now prints right after `tmux windows
running a program:`.

An idle host prints (measured on ps1 `pi21`; the six lines are old connections from the
site gateway, listed but not use; `::ffff:` is how the host writes an IPv4 address):

```
you: 203.0.113.7 port 50000
other ssh connections (address:port):
  ::ffff:<gateway address>:57646
  ... five more lines like it
tmux: no clients (no server running on /tmp/tmux-1000/default)
tmux clients:
tmux windows running a program:
ssh terminals (who -u):
newest change in ~/Uploads: 5808 s ago
commands running for other logins:
verdict: idle
```

The `tmux: no clients (...)` line is not a failure: the message is `no server running on
...` or `error connecting to ... (No such file or directory)` (the latter on `pi-sw1-p2`,
where nobody had logged in). Any other tmux message gives `unknown`, `error connecting to
... (Permission denied)` included: a server may be running there. A tmux server whose
windows ran a `bash` script sleeping in `sleep 120`, a `sleep 120 &` typed at a shell
prompt, an idle shell and `tail` (a private test server on `pi-sw1-p2`) listed the first two
only, with `active: a program running in a tmux window` (measured before the 5-minute rule:
now they count only while their session had a key press in the last 5 minutes). The old
`sftp-server` sessions of the gateway are not listed (they were, before the 5-minute
exception).

Another agent running `ssh host 'sleep 60'` (a separate non-interactive connection, no
terminal; measured on `pi21`) prints:

```
other ssh connections (address:port):
  ::ffff:203.0.113.7:50001
tmux: no clients (no server running on /tmp/tmux-1000/default)
tmux clients:
tmux windows running a program:
ssh terminals (who -u):
newest change in ~/Uploads: 5820 s ago
commands running for other logins:
  pid 11793, running 10 s: sleep 60
active: 1 command(s) running for another login
verdict: in use
```

If the connection list holds an address that is neither the gateway nor yours and nothing
else explains it, ask the user before touching the board, even when the verdict is `idle`:
a connection with a quiet command (for example a long `scp` through an old master) can slip
past the checks.

A second person on the board prints (a **test demonstration; do not repeat it**: a login
with `ssh -tt`, which joins tmux, twelve seconds after typing a command; measured before the
`commands running` and `tmux windows` parts existed, which list nothing here: tmux is skipped
and the window is back at its shell; the second user shares your address, so only the port
tells them apart):

```
other ssh connections (address:port):
  ::ffff:203.0.113.7:50002
tmux clients:
  /dev/pts/0 default-0 idle 12 s
tmux windows running a program:
ssh terminals (who -u):
  pts/0 (203.0.113.7) idle >= 0 s
newest change in ~/Uploads: 5495 s ago
commands running for other logins:
active: tmux client, 12 s ago
active: ssh terminal, 0 s ago
verdict: in use
```

A terminal login that is not in tmux shows in the `ssh terminals` line and as `active: ssh
terminal`. Read the last line. The MCP tools take a non-zero exit status of the script as
`unknown`; run by hand, read the last line all the same.

### Leaving out your own web terminal

To leave your own open web terminal out of a check, make a fresh nonce (16 to 64 letters and
digits), type `tmux set-option -p @fo_self <nonce>` in it, and put the nonce in the script's
`self=''`. It prints `left out as yours: …` only when exactly one pane carries the nonce, its
window's login session S (not `default`) is in the group of an existing `default` with one
client, started by the ssh login on that client's terminal; else `yours: nothing left out
(<why>)`. Never hidden: programs in any window (yours too), other logins' commands,
`~/Uploads`, connections, any second client. S's key presses do not count for the windows rule
(its windows are listed under `default`). The MCP tools do not offer this.

### Recognising the website's terminal

The web terminal's ssh logins all come from the site's gateway (the WebSSH proxy), so they
share one source address that is neither yours nor another user's: it is the address that
repeats in the `other ssh connections` list and in the `who` host column (on ps1 `pi21`
every web-terminal and site-tool connection came from one address, and it was not mine). A
terminal login from that address with a tmux client is a person on the board page. The same address also appears on terminal-less connections made
by the site's own tooling, which is why only terminal (tmux/`pts`) activity and `~/Uploads`
count, not the connection list.

### Limits

- **Your own address may not be unique.** From inside welland's network the host may see
  the router's address for you and for everyone else inside, so addresses cannot tell you
  from them; the source **port** of your master connection does, and the command excludes
  exactly that address and port. It does not cover a second ssh process of yours that is
  not the master (a separate `ssh -tt` of yours is a different port and counts as another
  user, correctly, if you keep it open).
- **One shared session.** Every interactive login gets its own window in the shared tmux
  session `default`, and every login sees and can type in every window, so a person on the
  web terminal sees what an agent types there and the reverse. `exit` closes only that
  window. Use non-interactive `ssh host cmd` for your own work. A person who wants a shell
  nobody else sees uses `ssh -t pi@<board> plain` (setup-pi 0.0.post126 and later).
- **Someone only watching** the web page, the camera, or a tmux window that has had no key
  press for 5 minutes is not detected. A viewer who is reading is not "using" the
  board by the activity rule.
- **A long job in the web terminal** (a 20-minute build watched on the camera) is
  seen only through `tmux windows running a program` (its shell runs under the tmux server,
  not sshd), and only for 5 minutes after the last key press in its session; after that it
  is listed under `tmux windows running a program, idle` and the verdict can be `idle`. Tell
  the user what is running before you disturb it. A job that is a shell busy on its own, with
  no child process, is missed, and so is one started with `nohup` or `&` that outlived its
  shell.
- **A forgotten program** left running in a tmux window (`minicom`, `htop`) counts as in use
  for 5 minutes after the last key press in its session, then as idle, listed with its pid,
  program and minutes since the last key press. Tell the user which program your work will
  disturb (a power cycle ends it).
- **Nothing shows web-page viewers** on welland or ps1: the page itself opens no
  connection until the terminal panel runs.
- **Claims cover only this machine's agents.** The MCP server's claims are seen by the agent
  sessions that share its broker, not by visitors or by agents on other machines. On the
  boards themselves there is no claim or reservation: the `/run/fpgas-online/` files on
  welland hosts (`arty.lock`, `fomu.lock`, `netv2.lock`, `tt-fpga.lock`, `verify.json`)
  belong to the host's own board check; they are not a way to claim a board. ps1 hosts have no `/run/fpgas-online/` at all. Do not rely on them.
- **Quiet non-interactive work is only partly seen.** A second agent's command shows while it
  runs (the `commands running` signal), but an old master of theirs that is only holding a
  transfer or forward open, a command that has finished and left results to be collected, or
  a file transfer through a connection older than 5 minutes are not. Ask the user when the
  connection list holds something unexplained.
- A host that does not answer ssh cannot be checked: say so and ask the user. A check
  that fails gives `verdict: unknown`, not `idle`.
- A welland Pi that is up but not offered (boards.md, "Pis welland does not offer") is
  checked the same way, over ssh with the site password. The MCP tools check it only with
  `allow_unoffered`, which the user must ask for; without it the verdict is `unknown` and says
  so.

## tinytapeout

A Tiny Tapeout board is checked twice, at the same time: the ssh check above, on the welland
Pi the board is plugged into (tinytapeout.md, "The board's Pi", says how to find it), and the
site's own rule below. **In use** if either says in use, else **unknown** if either says
unknown, else **idle**. A board page that names no Pi means the board is not connected:
unknown.

The site rule: the board's own daemon reports who is attached. One GET:

```sh
S=fpga-2
curl -sS -A fpgas-online-skill "https://tinytapeout.fpgas.online/board/$S/status.json" |
  jq -c '{reachable, clients, idle: .idle_display.state}'
```

For a connected, idle board it prints `{"reachable":true,"clients":0,"idle":"loaded"}`; for a
slug the site lists but no Pi reports `{"reachable":false,"clients":null,"idle":null}` (the
response is `{"reachable": false, "error": "not connected"}`). A slug the site does not list
answers HTTP 404.

- `clients` is the number of open serial connections to the board. A person on the board
  page's terminal counts, and so does any agent with a serial connection. It is
  a live count but **lags**: the site caches `status.json` for 5 s and the page polls every
  10 s. It briefly also counts the daemon's own REPL connection and an HTTP enable (a false
  "in use", which is safe), and a visitor whose WebSocket arrives while the daemon has the
  board is held, not counted, for up to 20 s (the state then says `in use`).
- `idle_display.state` (from the daemon's code; the quiet time is 60 s): `loaded` means the
  idle display is on the board and nothing has happened for at least 60 s. `waiting` means
  the board **was used less than 60 s ago** (a WebSocket closed, an enable or upload ended):
  someone may be about to come back, so it is not idle; wait about 75 s and read again.
  Still `waiting` after two such re-reads means the board keeps being used: treat it as in
  use and ask the user.
  `in use` means a serial client is connected or a load is running. `left: <design>` means a
  design somebody loaded is still on the board, but nobody is connected and nothing has
  happened for the 60 s quiet time: a design left behind is not someone using the board, so
  it counts as idle like `loaded`, and your work replaces it (say which design you replaced).
  After a boot the Pi's boot check leaves an FPGA board running its own design without the
  SDK; while nobody has used the board since, the state says `loaded`. A board without the
  SDK otherwise says `left: the SDK is not running` (a visitor soft-reset it at the raw REPL,
  for example); it is idle the same way. `board not
  present` and `failed: ...` are not idle either. A chip board normally says `not an fpga
  board`, and `in use` as above; nothing else it says is about use. It has its own rule below.
  `idle_display` is `null` when the board is not reachable, or when its Pi runs without an
  idle display (not the default): unknown for an FPGA board; a chip board is then judged by
  `clients` alone, which misses a visitor who is held.
- `board.present: false` means the Pi does not see the board on USB: unknown, for both kinds.
- **Idle** (FPGA board) is `reachable: true`, `clients: 0` and `idle_display.state` `loaded`
  or `left: <design>` on two reads at least 20.5 s apart (15 s, plus the site's 5 s cache).
  Anything else is not idle. The MCP server's check fetches `status.json` afresh for each read and
  never answers from its own 10 s cache, which would make two reads one.
- **Idle** (chip board) is `reachable: true`, `board.present: true`, `clients: 0` and
  an `idle_display.state` other than `in use` on two reads at least 20.5 s apart. `clients`
  above 0 or `in use` is in use; anything unreadable is unknown.
- **A welland Pi that carries a Tiny Tapeout board** (a registry board whose `type` starts
  with `TT`) is in use when that board is: the registry board's `id` is the board's USB serial
  (`board.usb_serial` in `status.json`), which finds its slug; apply the site rule as well as
  the ssh check. A web visitor on the Tiny Tapeout page then counts for the Pi too. A board
  whose serial the Pi did not report, or that the Tiny Tapeout site does not list (read the
  home page again first), cannot be checked for web visitors: unknown.

Nothing is changed by these GETs; poll at most every 10 s.

## What to do

- In use: do not cycle, do not load, do not write to `~/Uploads`. Pick another host
  (boards.md) or tell the user what the check showed (the `active:` lines and their times).
- Idle: go ahead, and tell the user, naming any program still running in an idle tmux
  window. Run the check again just before a destructive step.
- Unsure: ask.
