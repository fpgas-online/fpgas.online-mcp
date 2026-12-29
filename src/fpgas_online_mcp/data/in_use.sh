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

t=$(tmux list-clients -F '#{client_activity} #{client_tty} #{session_name}' 2>&1) || {
  case "$t" in
    *"no server running"*|*"error connecting"*"(No such file or directory)"*) printf 'tmux: no clients (%s)\n' "$t" ;;
    *) printf 'tmux: unexpected: %s\n' "$t"; unknown=1 ;;
  esac
  t=; }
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
pp=$(tmux list-panes -a -F '#{?pane_dead,,#{pane_pid} #{session_activity} #{pane_current_command}}' 2>&1) || {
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
help='/usr/share/fpgas-online-setup-pi/tmux-help'
kept=$(printf '%s\n---\n%s\n' "$pt" "$wu" | awk -v help="$help" '
  !rest { if ($0 == "---") { rest=1; next }
          if ($1 ~ /^\/dev\/pts\/[0-9]+$/ && $2 == "tail" && index($0, help)) pane[substr($1, 6)]=1; next }
  { for (k=1; k<=NF; k++) if ($k ~ /^pts\//) break; if (!(k<=NF && ($k in pane))) print }') || {
  cannot "ssh terminals (awk failed)"; kept=$wu; }
left=$(printf '%s\n---\n%s\n' "$pt" "$wu" | awk -v help="$help" '
  !rest { if ($0 == "---") { rest=1; next }
          if ($1 ~ /^\/dev\/pts\/[0-9]+$/ && $2 == "tail" && index($0, help)) pane[substr($1, 6)]=1; next }
  { for (k=1; k<=NF; k++) if ($k ~ /^pts\//) break; if (k<=NF && ($k in pane)) printf " %s %s", $k, $NF }') ||
  cannot "ssh terminals (awk failed)"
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
logins=$(ps -A -o pid=,ppid=,etimes=,args=) || cannot "commands of other logins (ps failed)"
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
