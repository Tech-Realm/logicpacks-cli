#!/usr/bin/env bash
# lp-guard: runs ON every lp machine and ends it when it is idle or past its deadline.
# Independent of the agent and of the Mac: if both disappear, the machine still dies.
#
#   idle  = for LP_IDLE_SEC: no activity (cgroup CPU >= LP_CPU_CORES cores, any GPU util >= 5 %, net >= 1 MB/min)
#     OR    for LP_IDLE_SEC: no lp heartbeat (/run/lp/heartbeat, touched by every `lp machine` call) while no
#           lp-tracked job (/run/lp/jobs/*.pid) is alive
#   deadline = LP_DEADLINE (epoch seconds, from --max-hours) -> always ends
#   LP_TTY_ACTIVE=1 (lpc gpu): typing in or output to a terminal (/dev/pts/N times) counts as activity, and every open
#           terminal gets a warning LP_WARN_SEC before an idle end; LP_IDLE_SEC=0 turns the idle end off (deadline only)
#
# End action by provider:
#   vast    DELETE the instance with the per-instance CONTAINER_API_KEY Vast injects (no account key on the box);
#           if that fails, stop it; if that fails, kill PID 1 (GPU billing stops when the container exits)
#   proxmox write /run/lp/END and power off; the node reaper destroys stopped lp CTs
#   sandbox kill PID 1; the sandbox-host reaper removes exited lp containers
#
# It ends nothing unless it is on a machine lp made: the marker /etc/lp-machine (LP_MACHINE_MARKER) is written by whatever
# rented or built the box (Vast onstart, the Proxmox template, the sandbox/local container image). On any other computer
# (a laptop, a server, a CI runner, a test) it logs "refusing" and exits. Tests stub the end action with LP_END_CMD.
set -u
CONF=${LP_GUARD_CONF:-/etc/lp-guard.env}
[ -f "$CONF" ] && . "$CONF"
: "${LP_PROVIDER:=vast}" "${LP_IDLE_SEC:=900}" "${LP_DEADLINE:=0}" "${LP_INTERVAL:=60}" "${LP_CPU_CORES:=0.25}"
: "${LP_NET_BYTES:=1048576}" "${LP_DRY_RUN:=0}" "${LP_TTY_ACTIVE:=0}" "${LP_WARN_SEC:=300}"
: "${LP_MACHINE_MARKER:=/etc/lp-machine}" "${LP_END_CMD:=}"
RUN=${LP_RUN_DIR:-/run/lp}; mkdir -p "$RUN/jobs"; LOG=$RUN/guard.log
log() { echo "$(date -u +%FT%TZ) $*" >> "$LOG"; }
now() { date +%s; }

cpu_usec() {  # container-scoped CPU time in microseconds
  if [ -r /sys/fs/cgroup/cpu.stat ]; then awk '/^usage_usec/{print $2; exit}' /sys/fs/cgroup/cpu.stat
  elif [ -r /sys/fs/cgroup/cpuacct/cpuacct.usage ]; then echo $(( $(cat /sys/fs/cgroup/cpuacct/cpuacct.usage) / 1000 ))
  elif [ -r /sys/fs/cgroup/cpu,cpuacct/cpuacct.usage ]; then echo $(( $(cat /sys/fs/cgroup/cpu,cpuacct/cpuacct.usage) / 1000 ))
  else awk '/^cpu /{print int(($2+$3+$4+$7+$8)*10000); exit}' /proc/stat; fi
}
net_bytes() { awk -F'[: ]+' 'NR>2 && $2!="lo" {s+=$3+$11} END{printf "%d", s}' /proc/net/dev; }
gpu_util() {
  command -v nvidia-smi >/dev/null 2>&1 || { echo 0; return; }
  nvidia-smi --query-gpu=utilization.gpu --format=csv,noheader,nounits 2>/dev/null | sort -n | tail -1 | tr -dc 0-9 | sed 's/^$/0/'
}
jobs_alive() {
  local n=0 f p
  for f in "$RUN"/jobs/*.pid; do
    [ -e "$f" ] || continue
    p=$(cat "$f" 2>/dev/null); if [ -n "$p" ] && kill -0 "$p" 2>/dev/null; then n=$((n+1)); else rm -f "$f"; fi
  done
  echo $n
}
tty_touched() {  # newest input/output time of any open terminal (the tty layer updates these itself, every few seconds)
  local n=0 f x
  for f in /dev/pts/[0-9]*; do
    [ -e "$f" ] || continue
    for x in $(stat -c '%X %Y' "$f" 2>/dev/null); do [ "$x" -gt "$n" ] && n=$x; done
  done
  echo $n
}
warn_ttys() {
  local f
  for f in /dev/pts/[0-9]*; do [ -w "$f" ] && printf '\r\n\033[33mLogicPacks: %s\033[0m\r\n' "$1" > "$f" 2>/dev/null; done
}
penv() { tr '\0' '\n' < /proc/1/environ 2>/dev/null | sed -n "s/^$1=//p" | head -1; }

end_machine() {
  local why=$1
  log "END reason=$why"
  echo "$why" > "$RUN/END"
  [ "$LP_DRY_RUN" = 1 ] && { log "dry run: not ending"; exit 0; }
  if [ ! -f "$LP_MACHINE_MARKER" ]; then
    log "refusing to end: $LP_MACHINE_MARKER is missing, so this is not a machine lp rented or built"; exit 0
  fi
  if [ -n "$LP_END_CMD" ]; then log "end via LP_END_CMD"; $LP_END_CMD "$why"; exit 0; fi   # tests: a stub, never kill/poweroff
  case "$LP_PROVIDER" in
    vast)
      local key=${CONTAINER_API_KEY:-$(penv CONTAINER_API_KEY)} id=${CONTAINER_ID:-$(penv CONTAINER_ID)}
      id=${id#C.}
      if [ -n "$key" ] && [ -n "$id" ]; then
        for i in 1 2 3; do
          code=$(curl -s -o "$RUN/destroy.out" -w '%{http_code}' -X DELETE -H "Authorization: Bearer $key" \
                 "https://console.vast.ai/api/v0/instances/$id/")
          log "destroy attempt $i http=$code"
          case "$code" in 2*) exit 0;; esac
          sleep 10
        done
        code=$(curl -s -o /dev/null -w '%{http_code}' -X PUT -H "Authorization: Bearer $key" -H 'Content-Type: application/json' \
               -d '{"state":"stopped"}' "https://console.vast.ai/api/v0/instances/$id/")
        log "stop http=$code"
      else
        log "no CONTAINER_API_KEY/CONTAINER_ID"
      fi
      sync; kill -TERM 1; sleep 20; kill -KILL 1 ;;
    proxmox) sync; (command -v poweroff >/dev/null && poweroff) || kill -TERM 1 ;;
    *) sync; kill -TERM 1; sleep 10; kill -KILL 1 ;;
  esac
  exit 0
}

[ -f "$RUN/heartbeat" ] || touch "$RUN/heartbeat"
t0=$(now); last_act=$t0; last_gpu=0; warned=0; warn_t=0
prev_cpu=$(cpu_usec); prev_net=$(net_bytes); prev_t=$t0
log "start provider=$LP_PROVIDER idle=${LP_IDLE_SEC}s deadline=$LP_DEADLINE"
while :; do
  sleep "$LP_INTERVAL"
  t=$(now); dt=$((t - prev_t)); [ "$dt" -le 0 ] && dt=1
  c=$(cpu_usec); nb=$(net_bytes); g=$(gpu_util)
  cores=$(awk -v a="$c" -v b="$prev_cpu" -v d="$dt" 'BEGIN{printf "%.3f", (a-b)/1e6/d}')
  netr=$(( (nb - prev_net) * 60 / dt ))
  prev_cpu=$c; prev_net=$nb; prev_t=$t
  active=0
  awk -v x="$cores" -v th="$LP_CPU_CORES" 'BEGIN{exit !(x>=th)}' && active=1
  [ "${g:-0}" -ge 5 ] && active=1
  [ "${g:-0}" -ge 20 ] && last_gpu=$t     # a busy GPU (training, rendering) is work even without lp heartbeats
  [ "$netr" -ge "$LP_NET_BYTES" ] && active=1
  if [ "$LP_TTY_ACTIVE" = 1 ]; then tt=$(tty_touched); since=$((t - dt - 10)); [ $((warn_t + 2)) -gt $since ] && since=$((warn_t + 2))
    [ "$tt" -gt "$since" ] && active=1; fi   # the warning this guard wrote (a tty time <= warn_t) is not activity
  [ $active = 1 ] && { last_act=$t; warned=0; }
  hb=$(stat -c %Y "$RUN/heartbeat" 2>/dev/null || echo "$t0"); [ "$hb" -lt "$t0" ] && hb=$t0
  nj=$(jobs_alive)
  idle_act=$((t - last_act)); idle_hb=$((t - hb))
  printf '{"t":%s,"cores":%s,"gpu":%s,"net_per_min":%s,"jobs":%s,"idle_activity_s":%s,"idle_heartbeat_s":%s,"deadline":%s}\n' \
    "$t" "$cores" "${g:-0}" "$netr" "$nj" "$idle_act" "$idle_hb" "$LP_DEADLINE" > "$RUN/guard.json"
  if [ "$LP_DEADLINE" -gt 0 ] && [ "$t" -ge "$LP_DEADLINE" ]; then end_machine "deadline"; fi
  [ "$LP_IDLE_SEC" -le 0 ] && continue      # idle end turned off by the owner: only the deadline ends it
  ws=$LP_WARN_SEC; [ "$ws" -gt $((LP_IDLE_SEC / 2)) ] && ws=$((LP_IDLE_SEC / 2))
  if [ "$LP_TTY_ACTIVE" = 1 ] && [ $warned = 0 ] && [ "$idle_act" -ge $((LP_IDLE_SEC - ws)) ] && [ "$idle_act" -lt "$LP_IDLE_SEC" ]; then
    warn_ttys "idle for $((idle_act / 60)) min: this GPU stops in $(( (LP_IDLE_SEC - idle_act + 59) / 60 )) min. Type anything to keep it."
    warned=1; warn_t=$(now); log "warned idle=${idle_act}s"
  fi
  if [ "$idle_act" -ge "$LP_IDLE_SEC" ]; then end_machine "idle: no cpu/gpu/net activity for ${idle_act}s"; fi
  # no heartbeat + no lp job ends the machine, unless the GPU was busy within the idle window (the deadline still caps it)
  if [ "$nj" -eq 0 ] && [ "$idle_hb" -ge "$LP_IDLE_SEC" ] && [ $((t - last_gpu)) -ge "$LP_IDLE_SEC" ]; then
    end_machine "idle: no lp heartbeat for ${idle_hb}s, no lp job and no GPU work"; fi
done
