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

One command shows everything. Run it whole, and give it whole to somebody who asks how to
check: a shorter check of your own (`who`, a look at `ps`) misses people. Set up ssh first
(ssh.md; `A` is the host's alias):

```sh
A=fo-ps1-pi3      # or fo-welland-pi-sw1-p2
ssh "$A" sh -s <<'EOF'
now=$(date +%s); win=300; unknown=
# a check that fails must never read as "nobody there": say which one, and the verdict is unknown
cannot() { printf 'could not check: %s\n' "$1"; unknown=1; }
for c in ss tmux who find awk ps sort tail stat date; do
  command -v "$c" > /dev/null || { printf 'missing tool on host: %s\n' "$c"; unknown=1; }
done
set -- $SSH_CONNECTION; me_ip=$1; me_port=$2
printf 'you: %s port %s\n' "$me_ip" "$me_port"

echo "other ssh connections (address:port):"
conns=$(ss -tnH state established '( sport = :22 )') || cannot "ssh connections (ss failed)"
printf '%s\n' "$conns" | awk -v ip="$me_ip" -v port="$me_port" '
  NF { p=$4; sub(/^\[/,"",p); sub(/\]:/,":",p); want=ip ":" port
    if (substr(p, length(p)-length(want)+1) != want) print "  " p }' || cannot "ssh connections (awk failed)"

# a caller's own web terminal, proven by a nonce it typed there (`tmux set-option -p @fo_self <nonce>`) and put
# between these quotes: its client, terminal and pane are left out only if every check below holds, else nothing is
# (the in-use page, "Leaving out your own web terminal")
self=''
logins=$(ps -A -o pid=,ppid=,etimes=,args=) || cannot "commands of other logins (ps failed)"
given=$self; mine=; my_s=; my_t=; my_p=
case "$self" in *[!ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789]*) self= ;; esac
[ "${#self}" -ge 16 ] && [ "${#self}" -le 64 ] || self=
if [ -n "$self" ]; then
  sp=$(tmux list-panes -a -F '#{pane_id}|#{pane_tty}|#{@login}|#{@fo_self}' 2>&1) || sp=
  sg=$(tmux list-sessions -F '#{session_name}|#{session_group}|#{session_attached}' 2>&1) || sg=
  sc=$(tmux list-clients -F '#{client_pid}|#{client_tty}|#{session_name}' 2>&1) || sc=
  mine=$(printf '%s\n---\n%s\n---\n%s\n---\n%s\n' "$sp" "$sg" "$sc" "$logins" | awk -v n="$self" '
    $0 == "---" { part++; next }
    part == 0 { k=split($0, f, "|"); if (k == 4 && f[4] == n && !(f[1] in seen)) { seen[f[1]]=1; c++; ptty=f[2]; s=f[3] }
                next }
    part == 1 { k=split($0, f, "|"); if (k == 3) { grp[f[1]]=f[2]; att[f[1]]=f[3] }; next }
    part == 2 { k=split($0, f, "|"); if (k == 3 && s != "" && f[3] == s) { cc++; cpid=f[1]; ctty=f[2] }; next }
    { pp[$1]=$2; a=$0; sub(/^ *[0-9]+ +[0-9]+ +[0-9]+ +/, "", a); args[$1]=a }
    END {
      if (c != 1) { print "no " (c+0) " panes carry the nonce"; exit }
      if (s !~ /^[A-Za-z0-9_-]+$/) { print "no its window names no login session"; exit }
      if (s == "default") { print "no its window names the shared session default"; exit }
      if (grp[s] != "default") { print "no its session is not in the group of default"; exit }
      if (grp["default"] != "default") { print "no no session default lists the windows of its group"; exit }
      if (cc != 1) { print "no its session has " (cc+0) " clients"; exit }
      if (att[s] != 1) { print "no tmux counts " (att[s]+0) " clients attached to its session"; exit }
      if (ctty !~ /^\/dev\/pts\/[0-9]+$/ || ptty !~ /^\/dev\/pts\/[0-9]+$/) { print "no no terminal for its client or pane"; exit }
      t=substr(ctty, 6); l=args[pp[cpid]]
      if (l !~ /^sshd(-session)?: [^ @]+@/) { print "no its client was not started by an ssh login"; exit }
      sub(/^[^@]*@/, "", l); sub(/ .*/, "", l); m=split(l, ts, ","); ok=0
      for (i=1; i<=m; i++) if (ts[i] == t) ok=1
      if (!ok) { print "no that login is not on the terminal of its client"; exit }
      print "ok " s " " t " " substr(ptty, 6) }') || mine="no the check failed (awk)"
fi
case "$mine" in
  "ok "*) set -- $mine; my_s=$2; my_t=$3; my_p=$4
          printf 'left out as yours: tmux client /dev/%s (session %s), ssh terminal %s, its pane %s\n' "$my_t" "$my_s" "$my_t" "$my_p" ;;
  "no "*) printf 'yours: nothing left out (%s)\n' "${mine#no }" ;;
  *) [ -n "$given" ] && echo "yours: nothing left out (the nonce is not of the form [A-Za-z0-9]{16,64})" ;;
esac

t=$(tmux list-clients -F '#{client_activity} #{client_tty} #{session_name}' 2>&1) || {
  case "$t" in
    *"no server running"*|*"error connecting"*"(No such file or directory)"*) printf 'tmux: no clients (%s)\n' "$t" ;;
    *) printf 'tmux: unexpected: %s\n' "$t"; unknown=1 ;;
  esac
  t=; }
if [ -n "$my_t" ]; then u=$(printf '%s\n' "$t" | awk -v x="/dev/$my_t" '$2 != x') && t=$u; fi
echo "tmux clients:"
printf '%s\n' "$t" | awk -v now="$now" 'NF { print "  " $2, $3, "idle", now-$1, "s" }' || cannot "tmux clients (awk failed)"
tmin=$(printf '%s\n' "$t" | awk -v now="$now" 'NF { i=($1 ~ /^[0-9]+$/ && $1 > 0) ? now-$1 : 0; if (m=="" || i<m) m=i } END { print m }') ||
  cannot "tmux clients (awk failed)"
# a job left running in a tmux window (a build started in the web terminal) has no sshd parent:
# a window is busy when its process has a child (a command, a script, a `job &`) or is itself not
# a shell or the help window's tail. A pane that has ended (kept by remain-on-exit, as setup-pi's help
# window was from 0.0.post126 until its PR 39) runs nothing and gives an empty line. A window counts while
# its session had a key press in the last $win s (#{session_activity}: key presses and attaching
# move it, output does not), or when tmux gives no such time; otherwise it is listed as idle with
# the minutes since the last key press
pf='#{pane_pid} #{session_activity} #{pane_current_command}'
[ -n "$my_s" ] && pf="#{?#{==:#{session_name},$my_s},,$pf}"
pp=$(tmux list-panes -a -F "#{?pane_dead,,$pf}" 2>&1) || {
  case "$pp" in
    *"no server running"*|*"error connecting"*"(No such file or directory)"*) ;;
    *) cannot "tmux windows ($pp)" ;;
  esac
  pp=; }
all=$(ps -A -o ppid=,args=) || cannot "running programs (ps failed)"
pw=$(printf '%s\n---\n%s\n' "$pp" "$all" | awk -v now="$now" -v win="$win" '
  !rest { if ($0 == "---") { rest=1; next }; if (!NF) next; $0="P " $0 }
  $1 == "P" { if ($2 !~ /^[0-9]+$/) next
              p=$2; a="?"; if (NF > 3 && $3 ~ /^[0-9]+$/ && $3 > 0) a=$3
              if (NF > 3) cmd[p]=$4; else cmd[p]=$3
              if (!(p in act) || a == "?" || (act[p] != "?" && a+0 > act[p]+0)) act[p]=a
              next }
  ($1 in cmd) { a=$0; sub(/^ *[0-9]+ +/,"",a); kid[$1]=a }
  END { for (p in cmd) if ((p in kid) || cmd[p] !~ /^-?(zsh|bash|sh|tail)$/) {
          what=cmd[p]; if (p in kid) what=substr(kid[p],1,60)
          if (act[p] != "?" && now-act[p] >= win)
            print "I  window pid " p " (" cmd[p] "), no key press for " int((now-act[p])/60) " min: " what
          else print "B  window pid " p " (" cmd[p] "): " what } }') || cannot "tmux windows (awk failed)"
pb=$(printf '%s\n' "$pw" | awk 'sub(/^B/, "")') || cannot "tmux windows (awk failed)"
pq=$(printf '%s\n' "$pw" | awk 'sub(/^I/, "")') || cannot "tmux windows (awk failed)"
echo "tmux windows running a program:"
[ -n "$pb" ] && printf '%s\n' "$pb"
printf 'tmux windows running a program, idle (no key press for %s s):\n' "$win"
[ -n "$pq" ] && printf '%s\n' "$pq"

# terminal logins: find the pts/N field, then the idle field (the last one that looks like
# `.`, `old`, H:MM or `?`, which is who's own "not known"; the login time is earlier on the line)
wu=$(who -u) || cannot "ssh terminals (who failed)"
# tmux records each of its panes as a login too (who: `pts/1 ... (tmux(1868).%0)`). The help window that
# setup-pi's login makes after a boot (a pane started as `cat .../fpgas-online-setup-pi/tmux-help; exec tail
# -f /dev/null`, never typed into) would read as a terminal used at that login. A terminal that tmux itself
# lists as that pane, still running its tail, is left out; the host text alone proves nothing, and every
# other pane stays: a pane typed into by `tmux send-keys` has no client of its own. When tmux cannot list
# its panes nothing is left out
pt=$(tmux list-panes -a -F '#{pane_tty} #{pane_current_command} #{pane_start_command}' 2>&1) || pt=
# one awk program for both lists (mode kept: the who lines that stay; mode left: the panes left out)
hp='BEGIN { n=split(drop, d, " "); for (i=1; i<=n; i++) mine[d[i]]=1 }
  !rest { if ($0 == "---") { rest=1; next }
          if ($1 ~ /^\/dev\/pts\/[0-9]+$/ && $2 == "tail" && index($0, "/usr/share/fpgas-online-setup-pi/tmux-help") &&
              index($0, "exec tail -f /dev/null")) pane[substr($1, 6)]=1
          next }
  { for (k=1; k<=NF; k++) if ($k ~ /^pts\//) break; out=(k<=NF && ($k in pane))
    if (mode == "kept" && !out && !(k<=NF && ($k in mine))) print; if (mode == "left" && out) printf " %s %s", $k, $NF }'
drop=; [ -n "$my_t" ] && drop="$my_t $my_p"
kept=$(printf '%s\n---\n%s\n' "$pt" "$wu" | awk -v mode=kept -v drop="$drop" "$hp") || { cannot "ssh terminals (awk failed)"; kept=$wu; }
left=$(printf '%s\n---\n%s\n' "$pt" "$wu" | awk -v mode=left -v drop= "$hp") || cannot "ssh terminals (awk failed)"
[ -n "$left" ] && printf 'left out of ssh terminals, the help window (setup-pi):%s\n' "$left"
# sshd names the terminals of each login (`sshd-session: pi@pts/0`). For one that who does not list, the
# terminal's access time says when somebody last typed there, as it does for who
lost=$(printf '%s\n---\n%s\n' "$wu" "$all" | awk '
  !rest { if ($0 == "---") rest=1; for (k=1; k<=NF; k++) if ($k ~ /^pts\//) seen[$k]=1; next }
  $2 ~ /^sshd(-session)?:$/ && $3 ~ /@pts\// { s=$3; sub(/^[^@]*@/,"",s); n=split(s,a,",")
    for (k=1; k<=n; k++) if (!(a[k] in seen)) print a[k] }') || cannot "ssh terminals (awk failed)"
w=$(printf '%s\n' "$kept" | awk '{ for (k=1; k<=NF; k++) if ($k ~ /^pts\//) break
  if (k>NF) next
  for (j=NF; j>k; j--) if ($j ~ /^(\.|\?|old|[0-9]+:[0-9]+)$/) break
  if (j<=k || $j == "?") { print "? " $k " " $NF; next }
  i=0; if ($j=="old") i=999999; else if ($j ~ /:/) { split($j,a,":"); i=a[1]*3600+a[2]*60 }
  print i, $k, $NF }') || cannot "ssh terminals (awk failed)"
for tty in $lost; do
  case " $drop " in *" $tty "*) continue ;; esac
  at=$(stat -c %X "/dev/$tty") && at=$((now - at)) || at='?'
  w=$(printf '%s\n%s %s (not-in-who)' "$w" "$at" "$tty")
done
echo "ssh terminals (who -u):"
printf '%s\n' "$w" | awk 'NF { print "  " $2, $3, "idle >=", $1, "s" }' || cannot "ssh terminals (awk failed)"
case "
$w" in *"
? "*) unknown=1 ;; esac
wmin=$(printf '%s\n' "$w" | awk '$1 != "?" && NF { if (m=="" || $1+0<m) m=$1+0 } END { print m }') ||
  cannot "ssh terminals (awk failed)"

umin=
if [ -d "$HOME/Uploads" ]; then
  u=$(find "$HOME/Uploads/" -printf '%T@\n') || cannot "~/Uploads (find failed)"
  u=$(printf '%s\n' "$u" | sort -n | tail -n 1)
  if [ -n "$u" ]; then umin=$((now - ${u%.*})); else cannot "~/Uploads (no time read)"; fi
fi
printf 'newest change in ~/Uploads: %s s ago\n' "${umin:-none}"

# commands running for other ssh logins (an agent's `ssh host 'flash...'`): any process that
# is a direct child of an sshd login other than yours, apart from tmux (counted above) and
# sftp-server older than 5 min (an idle file-transfer session, not a running command). All users'
# processes: `ssh host 'sudo flash...'` runs as root
echo "commands running for other logins:"
procs=$(printf '%s\n' "$logins" | awk -v me="$$" -v win="$win" '
  { pid=$1; ppid[pid]=$2; et[pid]=$3; a=$0; sub(/^ *[0-9]+ +[0-9]+ +[0-9]+ +/,"",a); args[pid]=a }
  END { r=me; n=0
        while (r != "" && r != 0 && args[r] !~ /^sshd(-session)?: [^ @]+@/ && n++ < 50) r=ppid[r]
        if (args[r] !~ /^sshd(-session)?: [^ @]+@/) { print "?"; exit }
        for (q in ppid) if (ppid[q] != r && args[ppid[q]] ~ /^sshd(-session)?: [^ @]+@/ && args[q] !~ /^tmux/ && !(args[q] ~ /sftp-server/ && et[q] >= win))
          print "  pid " q ", running " et[q] " s: " substr(args[q],1,70) }') ||
  cannot "commands of other logins (awk failed)"
if [ "$procs" = "?" ]; then echo "  could not find your own login in the process list"; unknown=1; procs=; fi
[ -n "$procs" ] && printf '%s\n' "$procs"
others=0
[ -n "$procs" ] && others=$(printf '%s\n' "$procs" | awk 'NF { n++ } END { print n+0 }')

verdict=idle
if [ -n "$tmin" ] && [ "$tmin" -lt "$win" ]; then verdict="in use"; printf 'active: tmux client, %s s ago\n' "$tmin"; fi
for kv in "ssh terminal:$wmin" "~/Uploads change:$umin"; do
  v=${kv#*:}
  if [ -n "$v" ] && [ "$v" -lt "$win" ]; then verdict="in use"; printf 'active: %s, %s s ago\n' "${kv%%:*}" "$v"; fi
done
if [ "$others" != 0 ]; then verdict="in use"; printf 'active: %s command(s) running for another login\n' "${others:-some}"; fi
if [ -n "$pb" ]; then verdict="in use"; echo "active: a program running in a tmux window"; fi
if [ "$verdict" = idle ] && [ -n "$unknown" ]; then verdict="unknown (treat as in use)"; fi
printf 'verdict: %s\n' "$verdict"
EOF
```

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
  (someone copying files or building).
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
