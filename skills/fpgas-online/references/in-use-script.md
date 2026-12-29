# The in-use script (welland and ps1)

The one command that tells whether someone is using a welland or ps1 host. What it prints, how
to read it and what to do then: the guide topic `in-use` (in-use.md). Run it whole, and give it
whole to somebody who asks how to check: a shorter check of your own (`who`, a look at `ps`)
misses people. Set up ssh first (ssh.md; `A` is the host's alias):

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

umin=; ua=
if [ -d "$HOME/Uploads" ]; then
  ua=$(find "$HOME/Uploads/" -printf '%T@\n') || cannot "~/Uploads (find failed)"
  u=$(printf '%s\n' "$ua" | sort -n | tail -n 1)
  if [ -n "$u" ]; then umin=$((now - ${u%.*})); else cannot "~/Uploads (no time read)"; fi
fi
printf 'newest change in ~/Uploads: %s s ago\n' "${umin:-none}"
# every change under $win s, newest first, ages only: a caller tells its own upload from another's by them. One
# awk, so a failure leaves no partial list ("?"); at most 20, then "and more"
if [ -n "$umin" ] && [ "$umin" -lt "$win" ]; then
  ul=$(printf '%s\n' "$ua" | awk -v now="$now" -v win="$win" '
    NF { s=$1; sub(/\..*/, "", s); a=now-s; if (a < win) { n++; v[n]=a } }
    END { for (i=2; i<=n; i++) { x=v[i]; for (j=i-1; j>=1 && v[j]>x; j--) v[j+1]=v[j]; v[j+1]=x }
          for (i=1; i<=n && i<=20; i++) printf "%s%d", (i>1 ? " " : ""), v[i]; if (n>20) printf " and more" }') || ul=
  printf 'changes in ~/Uploads under %s s (s ago): %s\n' "$win" "${ul:-?}"
fi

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
