#!/usr/bin/env bash
# guest_workload.sh: memory use on a repeatable schedule, inside a Firecracker guest.
#
# setup_firecracker.sh copies this file into the guest root file system as
# /usr/local/bin/memoryos-workload and adds a systemd service that starts it at boot.
# Nothing else in the guest needs to change, and the guest needs no network.
#
# The guest kernel command line picks the profile and the seed. launch_microvms.sh
# sets them for each microVM:
#     memoryos.vm=vm-0001 memoryos.profile=web memoryos.seed=11
#
# Profiles follow the MemoryOS workload families: web, batch, ml_inference, ci_build,
# agent_sandbox, idle, leaky. Every size is a percentage of the guest's MemTotal when
# the script starts (the balloon is empty at boot, so that is close to the VM's size).
# The schedules were written for this lab. They are not recordings of real services;
# the memory they use is real, the shape of the demand is invented.
#
# The memory is really used: each step starts a process that fills its buffer, which
# touches every page. python3 does this (the Firecracker CI Ubuntu 24.04 root file
# system ships python3 3.12). Without python3 it falls back to `head | tail`, which
# keeps the whole input in memory.
#
# Every step is logged to stdout; the systemd unit sends stdout to the serial console,
# which launch_microvms.sh saves as /srv/fc-lab/run/<vm>/serial.log:
#     memoryos-workload vm=vm-0001 t=125 profile=web step=spike mib=180 secs=30 base_mib=410 result=ok
#     memoryos-meminfo vm=vm-0001 t=130 total_mib=985 available_mib=512 free_mib=430
# result=killed means the step's process was killed with SIGKILL, which inside the
# guest is almost always the kernel OOM killer.
#
# Preview a schedule without allocating anything (any Linux or macOS with bash):
#     MEMORYOS_PROFILE=batch MEMORYOS_SEED=12 MEMORYOS_TOTAL_MIB=990 bash guest_workload.sh --plan 20
# The same seed gives the same schedule with the same bash version. bash versions use
# different random generators, so a preview on macOS (bash 3.2) differs from the guest (bash 5.2).

set -euo pipefail

PROFILES="web batch ml_inference ci_build agent_sandbox idle leaky"
FOREVER_S=31536000   # one year: "until the VM stops"

usage() {
  cat <<'EOF'
Usage: guest_workload.sh            run the schedule forever (inside a guest)
       guest_workload.sh --plan N   print the first N steps and exit; allocates nothing

Settings come from the kernel command line (memoryos.vm, memoryos.profile, memoryos.seed)
or from the environment, which wins: MEMORYOS_VM, MEMORYOS_PROFILE, MEMORYOS_SEED,
MEMORYOS_TOTAL_MIB (only needed where /proc/meminfo does not exist).
Profiles: web batch ml_inference ci_build agent_sandbox idle leaky
EOF
}

die() {
  echo "memoryos-workload error: $*" >&2
  exit 2
}

PLAN=0
PLAN_STEPS=0
case "${1:-}" in
  --plan)
    PLAN=1
    PLAN_STEPS=${2:-20}
    [[ "$PLAN_STEPS" =~ ^[0-9]+$ ]] && [ "$PLAN_STEPS" -gt 0 ] || die "--plan needs a positive number of steps, got '$PLAN_STEPS'"
    ;;
  -h | --help)
    usage
    exit 0
    ;;
  "") ;;
  *)
    usage >&2
    die "unknown argument '$1'"
    ;;
esac

# Value of NAME=value on the kernel command line, or nothing.
cmdline_value() {
  local name=$1 word
  [ -r /proc/cmdline ] || return 0
  for word in $(cat /proc/cmdline); do
    case $word in
      "$name="*)
        printf '%s' "${word#*=}"
        return 0
        ;;
    esac
  done
  return 0
}

VM=${MEMORYOS_VM:-$(cmdline_value memoryos.vm)}
VM=${VM:-$(hostname 2>/dev/null || echo guest)}
PROFILE=${MEMORYOS_PROFILE:-$(cmdline_value memoryos.profile)}
PROFILE=${PROFILE:-web}
SEED=${MEMORYOS_SEED:-$(cmdline_value memoryos.seed)}
SEED=${SEED:-1}

case " $PROFILES " in
  *" $PROFILE "*) ;;
  *) die "unknown profile '$PROFILE'; use one of: $PROFILES" ;;
esac
[[ "$SEED" =~ ^[0-9]+$ ]] || die "the seed must be a whole number, got '$SEED'"

if [ -n "${MEMORYOS_TOTAL_MIB:-}" ]; then
  TOTAL_MIB=$MEMORYOS_TOTAL_MIB
elif [ -r /proc/meminfo ]; then
  TOTAL_MIB=$(awk '/^MemTotal:/ { print int($2 / 1024) }' /proc/meminfo)
else
  die "cannot read /proc/meminfo; set MEMORYOS_TOTAL_MIB (for example 990) to preview with --plan"
fi
[[ "$TOTAL_MIB" =~ ^[0-9]+$ ]] && [ "$TOTAL_MIB" -ge 64 ] || die "guest memory looks wrong: '$TOTAL_MIB' MiB"

if [ "$PLAN" = 0 ] && ! command -v python3 >/dev/null 2>&1; then
  echo "memoryos-workload warning: python3 not found, using head|tail to hold memory; the leaky profile needs python3" >&2
  [ "$PROFILE" != leaky ] || die "the leaky profile needs python3 in the guest"
fi

# Seed bash's generator. rand() sets the global R instead of printing, because
# $(...) runs in a subshell, which would not advance this shell's generator.
RANDOM=$SEED
R=0
M=0
T=0
PLAN_T=0
STEPS_DONE=0
BASE_PID=""
BASE_MIB=0
BG_PIDS=()

rand() { # LOW HIGH: R = a whole number from LOW to HIGH
  R=$(($1 + RANDOM % ($2 - $1 + 1)))
}

pct() { # PERCENT: M = that share of the guest's memory, in MiB
  M=$((TOTAL_MIB * $1 / 100))
}

now() { # T = seconds since guest boot (or since the start of a --plan preview)
  local up
  if [ "$PLAN" = 1 ]; then
    T=$PLAN_T
  else
    read -r up _ </proc/uptime
    T=${up%.*}
  fi
}

log() {
  now
  printf 'memoryos-workload vm=%s t=%s profile=%s %s\n' "$VM" "$T" "$PROFILE" "$*"
}

plan_advance() { # SECONDS: move the preview clock and stop after PLAN_STEPS steps
  PLAN_T=$((PLAN_T + $1))
  STEPS_DONE=$((STEPS_DONE + 1))
  if [ "$STEPS_DONE" -ge "$PLAN_STEPS" ]; then
    exit 0
  fi
}

# Hold MIB of memory for SECONDS in a child process, then free it.
# Exit status 137 means the child was killed with SIGKILL (the guest's OOM killer).
run_hold() {
  local mib=$1 secs=$2
  if command -v python3 >/dev/null 2>&1; then
    python3 -c '
import sys, time
size = int(sys.argv[1]) << 20
block = b"\x01" * size   # filling the buffer writes every page, so the memory is in use
time.sleep(float(sys.argv[2]))
' "$mib" "$secs"
  else
    # tail keeps its last line in memory; input without newlines is one long line.
    { head -c "$((mib * 1048576))" /dev/zero; sleep "$secs"; } | tail -n 1 >/dev/null
  fi
}

# Stop a background process and its direct children.
stop_pid() {
  local pid=${1:-} kids
  [ -n "$pid" ] || return 0
  kids=$(pgrep -P "$pid" 2>/dev/null || true)
  kill -TERM "$pid" 2>/dev/null || true
  if [ -n "$kids" ]; then
    # shellcheck disable=SC2086 # one pid per word
    kill -TERM $kids 2>/dev/null || true
  fi
  wait "$pid" 2>/dev/null || true
}

# Keep MIB of long-lived memory in use, like a service's resident set. A small
# supervisor restarts the holder if the OOM killer takes it, and logs that.
set_base() {
  local mib=$1
  if [ "$PLAN" = 1 ]; then
    BASE_MIB=$mib
    log "base mib=$mib plan"
    return 0
  fi
  [ "$mib" != "$BASE_MIB" ] || [ -z "$BASE_PID" ] || return 0
  stop_pid "$BASE_PID"
  BASE_PID=""
  BASE_MIB=$mib
  if [ "$mib" -gt 0 ]; then
    (
      while :; do
        rc=0
        run_hold "$mib" "$FOREVER_S" || rc=$?
        log "step=base mib=$mib result=killed rc=$rc restarting_in=5s"
        sleep 5
      done
    ) &
    BASE_PID=$!
    log "step=base mib=$mib result=started"
  fi
}

# One step: use MIB more memory (on top of the base) for SECONDS, then free it.
step() {
  local label=$1 mib=$2 secs=$3 rc=0 result
  if [ "$PLAN" = 1 ]; then
    log "step=$label mib=$mib secs=$secs base_mib=$BASE_MIB plan"
    plan_advance "$secs"
    return 0
  fi
  if [ "$mib" -gt 0 ]; then
    run_hold "$mib" "$secs" || rc=$?
  else
    sleep "$secs" || rc=$?
  fi
  case $rc in
    0) result=ok ;;
    137) result=killed ;;
    *) result=failed-$rc ;;
  esac
  log "step=$label mib=$mib secs=$secs base_mib=$BASE_MIB result=$result"
}

# A slow leak: hold START MiB, add STEP MiB every EVERY seconds up to CAP MiB, then
# exit, the way a leaking service is restarted.
leak_cycle() {
  local start=$1 step_mib=$2 every=$3 cap=$4 rc=0 result secs
  secs=$(((cap - start) / step_mib * every + every))
  if [ "$PLAN" = 1 ]; then
    log "step=leak start_mib=$start step_mib=$step_mib every_s=$every cap_mib=$cap secs=$secs plan"
    plan_advance "$secs"
    return 0
  fi
  python3 -c '
import sys, time
vm, profile, start, step, every, cap = sys.argv[1], sys.argv[2], *(int(a) for a in sys.argv[3:7])
blocks = [b"\x01" * (start << 20)]
held = start
while held + step <= cap:
    time.sleep(every)
    blocks.append(b"\x01" * (step << 20))
    held += step
    with open("/proc/uptime") as f:
        t = f.read().split(".")[0]
    print(f"memoryos-workload vm={vm} t={t} profile={profile} step=leak held_mib={held}", flush=True)
time.sleep(every)
' "$VM" "$PROFILE" "$start" "$step_mib" "$every" "$cap" || rc=$?
  case $rc in
    0) result=ok ;;
    137) result=killed ;;
    *) result=failed-$rc ;;
  esac
  log "step=leak-restart cap_mib=$cap result=$result"
}

# Print the guest's own view of its memory every 10 seconds, to compare with what
# Firecracker's balloon statistics, the agent and the Console report.
report_meminfo() {
  while :; do
    read -r up _ </proc/uptime
    awk -v vm="$VM" -v t="${up%.*}" '
      /^MemTotal:/     { total = $2 }
      /^MemAvailable:/ { avail = $2 }
      /^MemFree:/      { free = $2 }
      END { printf "memoryos-meminfo vm=%s t=%s total_mib=%d available_mib=%d free_mib=%d\n", vm, t, total / 1024, avail / 1024, free / 1024 }
    ' /proc/meminfo
    sleep 10
  done
}

cleanup() {
  trap - EXIT TERM INT
  local pid
  for pid in ${BG_PIDS[@]+"${BG_PIDS[@]}"} $BASE_PID; do
    stop_pid "$pid"
  done
}

# --------------------------------------------------------------------------
# Profiles. Peaks stay at or below about 75% of guest memory, so a guest with its
# full allocation (the static case) should not need the OOM killer.
# --------------------------------------------------------------------------

profile_web() { # steady service: base 35-45%, small noise, a spike now and then
  rand 35 45; pct "$R"; set_base "$M"
  while :; do
    rand 1 6
    if [ "$R" -eq 1 ]; then
      rand 15 22; pct "$R"; local m=$M
      rand 20 40; step spike "$m" "$R"
    else
      rand 0 8; pct "$R"; local m=$M
      rand 30 60; step noise "$m" "$R"
    fi
  done
}

profile_ml_inference() { # a loaded model: base 50-60%, rare spikes
  rand 50 60; pct "$R"; set_base "$M"
  while :; do
    rand 1 10
    if [ "$R" -eq 1 ]; then
      rand 10 15; pct "$R"; local m=$M
      rand 30 60; step spike "$m" "$R"
    else
      rand 0 4; pct "$R"; local m=$M
      step noise "$m" 60
    fi
  done
}

profile_batch() { # idle, then a big job, again and again
  pct 5; set_base "$M"
  while :; do
    rand 120 300; step idle 0 "$R"
    rand 45 70; pct "$R"; local m=$M
    rand 60 180; step job "$m" "$R"
  done
}

profile_ci_build() { # sawtooth: memory climbs through six build steps, then drops
  pct 3; set_base "$M"
  local s
  while :; do
    for s in 1 2 3 4 5 6; do
      pct $((8 + s * 9)); local m=$M
      rand 15 25; step "build-$s" "$m" "$R"
    done
    rand 60 120; step idle 0 "$R"
  done
}

profile_agent_sandbox() { # mostly idle, sudden tool runs that need a lot for a short time
  pct 8; set_base "$M"
  while :; do
    rand 60 300; step idle 0 "$R"
    rand 25 50; pct "$R"; local m=$M
    rand 20 90; step burst "$m" "$R"
  done
}

profile_idle() { # parked VM
  pct 5; set_base "$M"
  while :; do
    step idle 0 300
  done
}

profile_leaky() { # grows 1% every 30 s from 20% to 75%, then "restarts"
  local start step_mib cap
  pct 20; start=$M
  pct 1; step_mib=$((M > 0 ? M : 1))
  pct 75; cap=$M
  while :; do
    leak_cycle "$start" "$step_mib" 30 "$cap"
    if [ "$PLAN" = 0 ]; then sleep 10; fi
  done
}

trap cleanup EXIT
trap 'exit 0' TERM INT

log "start seed=$SEED total_mib=$TOTAL_MIB plan=$PLAN"
if [ "$PLAN" = 0 ] && [ -r /proc/meminfo ]; then
  report_meminfo &
  BG_PIDS+=($!)
fi
"profile_$PROFILE"
