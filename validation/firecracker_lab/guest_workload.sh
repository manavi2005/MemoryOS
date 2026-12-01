#!/usr/bin/env bash
# guest_workload.sh: memory use on a repeatable schedule, inside a Firecracker guest.
#
# setup_firecracker.sh copies this file into the guest root file system as
# /usr/local/bin/memoryos-workload and adds a systemd service that starts it at boot.
# Nothing else in the guest needs to change, and the guest needs no network. Because
# the file is copied into the image, an edit here reaches the guests only after
# setup_firecracker.sh has run again (it rebuilds the image every time) and the
# microVMs have been started again with launch_microvms.sh up.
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
# Timing. Steps follow a planned clock that counts seconds from the moment the
# workload started. The first step is planned to start at 0, and each step is planned
# to start when the one before it is planned to end. A step that would start early
# waits for its planned start; a step that is due or overdue starts at once. A step
# that uses memory fills its buffer and then holds it until its planned end, not for
# a fixed time after the fill, and frees it at once if the fill finished after the
# planned end. An idle step sleeps until its planned end. So a slow fill does not push
# every later step back, and the same seed gives the same demand over time as long as
# the fills keep up. If fills are slower than the steps, the guest falls behind plan
# until an idle step lets it catch up; late_s in the log shows by how much.
# Before this, each step held its memory for its full length after the fill. In the
# 1 December 2026 runs the fills took 0.28 to 0.82 s per MiB in the nested guests, and
# one 118 s step took 819 s, so the two runs drifted apart in time.
# Two parts are not anchored and behave as before: the base holder keeps its memory
# until the VM stops, and the leaky profile grows on its own timer (python sleeps
# between growth steps), so a slow fill delays the rest of its cycle.
#
# Every step is logged to stdout; the systemd unit sends stdout to the serial console,
# which launch_microvms.sh saves as /srv/fc-lab/run/<vm>/serial.log. The format (these
# numbers are made up):
#     memoryos-workload vm=vm-0001 t=35 profile=web start seed=11 total_mib=985 plan=0 start_uptime_s=34.87
#     memoryos-workload vm=vm-0001 t=124 profile=web step=spike mib=180 secs=30 base_mib=410 result=ok planned_start=60 fill_s=21.40 late_s=0.03
#     memoryos-meminfo vm=vm-0001 t=130 total_mib=985 available_mib=512 free_mib=430
# t is the guest's uptime in whole seconds when the line was written; a step's line is
# written when the step ends. start_uptime_s is the guest uptime the planned clock
# counts from. planned_start is the step's planned start in seconds on that clock.
# fill_s is the time from the step's start until its buffer was full, python3's
# start-up included (0.00 for an idle step, - if the process died before the buffer
# was full). late_s is how late the step started against plan: 0.00 if it was early
# and waited; a few hundredths of a second are normal overhead between steps.
# Logs written before this change, including the 1 December 2026 runs, end with the
# result= field and have no start_uptime_s.
# result=killed means the step's process was killed with SIGKILL (exit status 137),
# which inside the guest is almost always the kernel OOM killer. result=failed-N means
# it exited with status N.
#
# Preview a schedule without allocating anything (any Linux or macOS with bash):
#     MEMORYOS_PROFILE=batch MEMORYOS_SEED=12 MEMORYOS_TOTAL_MIB=990 bash guest_workload.sh --plan 20
# The preview prints the planned clock as t. The same seed gives the same schedule with
# the same bash version. bash versions use different random generators, so a preview on
# macOS (bash 3.2) differs from the guest (bash 5.2).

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
P=0          # the planned clock: seconds since the workload started, by the schedule
U=0
CS=0
START_CS=0   # the guest's uptime when the workload started, in hundredths of a second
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

now() { # T = seconds since guest boot (or the planned clock in a --plan preview)
  local up
  if [ "$PLAN" = 1 ]; then
    T=$P
  else
    read -r up _ </proc/uptime
    T=${up%.*}
  fi
}

log() {
  now
  printf 'memoryos-workload vm=%s t=%s profile=%s %s\n' "$VM" "$T" "$PROFILE" "$*"
}

plan_advance() { # SECONDS: move the planned clock and stop after PLAN_STEPS steps
  P=$((P + $1))
  STEPS_DONE=$((STEPS_DONE + 1))
  if [ "$STEPS_DONE" -ge "$PLAN_STEPS" ]; then
    exit 0
  fi
}

# Times for the planned clock are kept in hundredths of a second, because bash only
# does whole-number arithmetic and Linux prints /proc/uptime with two decimals.
to_cs() { # SECONDS (for example 123.45): CS = the same time in hundredths of a second
  local whole=${1%%.*} frac=00
  case $1 in *.*) frac=${1#*.}00 ;; esac
  CS=$((10#$whole * 100 + 10#${frac:0:2}))
}

uptime_cs() { # U = the guest's uptime, in hundredths of a second
  local up
  read -r up _ </proc/uptime
  to_cs "$up"
  U=$CS
}

fmt_s() { # HUNDREDTHS: print them as seconds with two decimals (12345 -> 123.45)
  printf '%d.%02d' $(($1 / 100)) $(($1 % 100))
}

sleep_until() { # HUNDREDTHS: sleep until the guest's uptime reaches it (at once if it has)
  while uptime_cs && [ "$U" -lt "$1" ]; do
    sleep "$(fmt_s $(($1 - U)))" || return $?
  done
}

# Fill MIB of memory in a child process, hold it until the guest's uptime reaches
# DEADLINE (hundredths of a second), then free it. If the fill finishes after the
# deadline, the memory is freed at once. Prints the guest's uptime, in seconds, at the
# moment the buffer was full. Exit status 137 means the child was killed with SIGKILL
# (the guest's OOM killer).
hold_until() {
  local mib=$1 deadline=$2 up
  if command -v python3 >/dev/null 2>&1; then
    python3 -c '
import sys, time
def uptime():
    with open("/proc/uptime") as f:
        return float(f.read().split()[0])
block = b"\x01" * (int(sys.argv[1]) << 20)   # filling the buffer writes every page, so the memory is in use
now = uptime()
print("%.2f" % now, flush=True)
deadline = float(sys.argv[2])
while now < deadline:
    time.sleep(deadline - now)
    now = uptime()
' "$mib" "$(fmt_s "$deadline")"
  else
    # tail keeps its last line in memory; input without newlines is one long line.
    # The left side's stdout goes to tail, so the fill time leaves through fd 3.
    {
      {
        head -c "$((mib * 1048576))" /dev/zero || exit $?
        read -r up _ </proc/uptime
        printf '%s\n' "$up" >&3
        sleep_until "$deadline"
      } | tail -n 1 >/dev/null
    } 3>&1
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
# The base is not on the planned clock: it holds its memory until the VM stops.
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
        uptime_cs
        hold_until "$mib" $((U + FOREVER_S * 100)) >/dev/null || rc=$?
        log "step=base mib=$mib result=killed rc=$rc restarting_in=5s"
        sleep 5
      done
    ) &
    BASE_PID=$!
    log "step=base mib=$mib result=started"
  fi
}

# One step: use MIB more memory (on top of the base), then free it. The step is planned
# from P to P + SECONDS on the planned clock (see Timing at the top of this file).
step() {
  local label=$1 mib=$2 secs=$3 rc=0 result planned_start planned_end began filled
  local late=0 fill_s=0.00
  if [ "$PLAN" = 1 ]; then
    log "step=$label mib=$mib secs=$secs base_mib=$BASE_MIB plan"
    plan_advance "$secs"
    return 0
  fi
  planned_start=$((START_CS + P * 100))
  planned_end=$((planned_start + secs * 100))
  uptime_cs
  if [ "$U" -lt "$planned_start" ]; then
    sleep_until "$planned_start" || true # ahead of plan: wait for the planned start
  else
    late=$((U - planned_start)) # due or behind plan: start at once
  fi
  uptime_cs
  began=$U
  if [ "$mib" -gt 0 ]; then
    filled=$(hold_until "$mib" "$planned_end") || rc=$?
    if [[ "$filled" =~ ^[0-9]+(\.[0-9]+)?$ ]]; then
      to_cs "$filled"
      fill_s=$(fmt_s $((CS > began ? CS - began : 0)))
    else
      fill_s=-
    fi
  else
    sleep_until "$planned_end" || rc=$?
  fi
  case $rc in
    0) result=ok ;;
    137) result=killed ;;
    *) result=failed-$rc ;;
  esac
  log "step=$label mib=$mib secs=$secs base_mib=$BASE_MIB result=$result planned_start=$P fill_s=$fill_s late_s=$(fmt_s "$late")"
  P=$((P + secs))
}

# A slow leak: hold START MiB, add STEP MiB every EVERY seconds up to CAP MiB, then
# exit, the way a leaking service is restarted. Not on the planned clock: python sleeps
# EVERY seconds between fills, so a slow fill stretches the cycle.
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

if [ "$PLAN" = 1 ]; then
  log "start seed=$SEED total_mib=$TOTAL_MIB plan=$PLAN"
else
  uptime_cs
  START_CS=$U # the planned clock counts from here
  log "start seed=$SEED total_mib=$TOTAL_MIB plan=$PLAN start_uptime_s=$(fmt_s "$START_CS")"
  if [ -r /proc/meminfo ]; then
    report_meminfo &
    BG_PIDS+=($!)
  fi
fi
"profile_$PROFILE"
