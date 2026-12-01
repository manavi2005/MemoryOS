#!/usr/bin/env bash
# launch_microvms.sh: boot, inspect, measure and stop the Firecracker microVMs of the
# MemoryOS lab. Run it inside the Linux VM, after setup_firecracker.sh.
#
#   bash launch_microvms.sh up [N]                    boot N microVMs (default 4, at most 16)
#   bash launch_microvms.sh status                    one line per microVM: process, memory, balloon, guest view
#   bash launch_microvms.sh balloon VM MIB            set one balloon by hand and watch it move
#   bash launch_microvms.sh watch [SECONDS] [FILE]    one CSV row per microVM every SECONDS (default 5), new FILE only
#   bash launch_microvms.sh summary FILE              summarise a CSV written by watch
#   bash launch_microvms.sh agent-config URL [HOST] [VMS]
#                                                     print a MemoryOS agent config for the running microVMs
#                                                     (optionally only some: a range such as 5-8 or a list such as 1,3,5,7)
#   bash launch_microvms.sh down                      stop every microVM (logs are kept)
#
# Every microVM is set up through its own Firecracker API socket with curl --unix-socket,
# in this order: logger, boot source, root drive, machine config, balloon, InstanceStart.
# The balloon is configured before boot, because Firecracker accepts a balloon device
# and its statistics setting only then:
#     {"amount_mib": 0, "deflate_on_oom": true, "stats_polling_interval_s": 1}
# The guests have no network. Each guest starts guest_workload.sh at boot; the kernel
# command line picks its profile and seed. The guest's serial console (kernel messages,
# OOM kills, workload log) goes to /srv/fc-lab/run/<vm>/serial.log.
#
# Settings (environment variables): LAB_DIR (default /srv/fc-lab), VCPUS (default 1),
# VM_MEM_MIB (one size for every VM instead of the table below), PAIRS (PAIRS=K makes
# VM K+1 a copy of VM 1, K+2 of VM 2 and so on: same size, profile and seed, so
# `PAIRS=4 bash launch_microvms.sh up 8` boots two identical groups side by side),
# PAIR_LAYOUT (how PAIRS places the copies: 'blocks', the default, is the layout just
# described; 'interleaved' makes VMs 2k-1 and 2k the pair instead, both on table row k,
# so `PAIRS=4 PAIR_LAYOUT=interleaved bash launch_microvms.sh up 8` boots VMs 1 and 2 as
# web 1024 MiB seed 11, 3 and 4 as batch, 5 and 6 as agent_sandbox and 7 and 8 as
# ci_build, and `agent-config URL HOST 1,3,5,7` hands one VM of each pair to MemoryOS).
#
# This script was run on 1 December 2026 for the first static against MemoryOS
# comparison: 4 microVMs on Firecracker 1.18, in a Lima Linux VM with nested
# virtualization on an Apple M4 Pro Mac. The results, and what they do and do not
# show, are in docs/validation/firecracker-results.md.

set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
LAB_DIR=${LAB_DIR:-/srv/fc-lab}
RUN="$LAB_DIR/run"
VCPUS=${VCPUS:-1}
VM_MEM_MIB=${VM_MEM_MIB:-}
PAIRS=${PAIRS:-0}
PAIR_LAYOUT=${PAIR_LAYOUT:-blocks}
MAX_VMS=16

die() {
  printf 'ERROR: %s\n' "$*" >&2
  exit 1
}
note() { printf '%s\n' "$*" >&2; }

usage() {
  sed -n '2,13p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

need() {
  local tool
  for tool in "$@"; do
    command -v "$tool" >/dev/null 2>&1 ||
      die "'$tool' is not installed. On Ubuntu: sudo apt-get install -y curl jq procps util-linux coreutils (setsid is in util-linux, pgrep in procps)"
  done
}

# The microVM table: index -> "memory_MiB workload_family". The family names are the
# MemoryOS workload families, so the same word is the guest's workload profile and the
# agent's "workload" field. Seeds are 10 + index, so a rerun repeats the same schedules.
# The table row (and seed) a VM uses: its own index, or with PAIRS=K the VM it copies
# (PAIR_LAYOUT=blocks) or row k for VMs 2k-1 and 2k (PAIR_LAYOUT=interleaved).
spec_index() {
  local i=$1
  if [ "$PAIRS" -gt 0 ] && [ "$PAIR_LAYOUT" = interleaved ]; then
    echo $(((i + 1) / 2))
  elif [ "$PAIRS" -gt 0 ] && [ "$i" -gt "$PAIRS" ]; then
    echo $(((i - 1) % PAIRS + 1))
  else
    echo "$i"
  fi
}

vm_spec() {
  local i=$1 mem profile
  case $(((i - 1) % 6)) in
    0) mem=1024 profile=web ;;
    1) mem=1024 profile=batch ;;
    2) mem=768 profile=agent_sandbox ;;
    3) mem=1024 profile=ci_build ;;
    4) mem=512 profile=idle ;;
    5) mem=768 profile=leaky ;;
  esac
  if [ -n "$VM_MEM_MIB" ]; then mem=$VM_MEM_MIB; fi
  echo "$mem $profile"
}

load_env() {
  [ -f "$LAB_DIR/lab.env" ] || die "$LAB_DIR/lab.env not found. Run setup_firecracker.sh first."
  # shellcheck disable=SC1091
  . "$LAB_DIR/lab.env"
  [ -x "$FC_BIN" ] || die "Firecracker binary $FC_BIN is missing; run setup_firecracker.sh again"
  [ -f "$KERNEL" ] || die "guest kernel $KERNEL is missing; run setup_firecracker.sh again"
  [ -f "$ROOTFS_BASE" ] || die "guest disk image $ROOTFS_BASE is missing; run setup_firecracker.sh again"
}

ensure_kvm() {
  [ -e /dev/kvm ] || die "/dev/kvm does not exist; nested virtualization is not active (see Troubleshooting in docs/validation/firecracker-lab.md)"
  # Every microVM opens /dev/kvm, so access must hold for the whole launch. Only the kvm
  # group does: systemd-logind rewrites the device's access list on any login session
  # change (sudo included), which removes a setfacl entry between one microVM and the next.
  if ! id -nG | tr ' ' '\n' | grep -qx kvm; then
    die "this shell is not in the kvm group, so microVMs after the first can fail with
       'Permission denied' on /dev/kvm. Run: sudo usermod -aG kvm \$USER, then open a new shell
       (on the Mac first close Lima's shared SSH connection:
        ssh -F ~/.lima/fc-lab/ssh.config -O exit lima-fc-lab)."
  fi
  [ -r /dev/kvm ] && [ -w /dev/kvm ] || die "no read/write access to /dev/kvm even in the kvm group; check: ls -l /dev/kvm"
}

# api METHOD SOCKET PATH [JSON]: one Firecracker API call. Prints the response body.
# Fails with Firecracker's own error text when the answer is not 2xx.
api() {
  local method=$1 sock=$2 path=$3 body=${4:-} out code
  local args=(--silent --show-error --max-time 5 --unix-socket "$sock" -X "$method"
    -H 'Accept: application/json' -w '\n%{http_code}' "http://localhost$path")
  if [ -n "$body" ]; then
    args+=(-H 'Content-Type: application/json' --data "$body")
  fi
  out=$(curl "${args[@]}") || {
    note "curl could not reach the Firecracker API at $sock ($method $path)"
    return 1
  }
  code=${out##*$'\n'}
  out=${out%"$code"}
  out=${out%$'\n'}
  case $code in
    2??) printf '%s' "$out" ;;
    *)
      note "Firecracker API $method $path answered HTTP $code: $out"
      return 1
      ;;
  esac
}

vm_ids() { # running or not, in boot order
  [ -f "$RUN/vms.txt" ] || return 0
  awk '{ print $1 }' "$RUN/vms.txt"
}

vm_field() { # VM_ID FIELD_NUMBER from vms.txt (1 id, 2 memory, 3 profile, 4 seed)
  awk -v id="$1" -v f="$2" '$1 == id { print $f }' "$RUN/vms.txt"
}

vm_pid() { # prints the pid if that VM's Firecracker process is alive
  local pid
  [ -f "$RUN/$1/pid" ] || return 0
  pid=$(cat "$RUN/$1/pid")
  # Check the process is still the Firecracker that owns this VM's socket, not a reused pid.
  if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null &&
    tr '\0' ' ' <"/proc/$pid/cmdline" 2>/dev/null | grep -qF -- "--api-sock $RUN/$1/api.sock"; then
    echo "$pid"
  fi
}

fc_pid_for_sock() { # SOCKET -> pid of the Firecracker process serving it, if any
  pgrep -f -- "--api-sock $1( |\$)" | head -n 1 || true
}

any_running() {
  local id
  for id in $(vm_ids); do
    [ -z "$(vm_pid "$id")" ] || return 0
  done
  return 1
}

rss_mib() { # PID -> resident memory of the Firecracker process, in MiB
  awk '/^VmRSS:/ { printf "%d", $2 / 1024 }' "/proc/$1/status" 2>/dev/null || echo ""
}

host_available_mib() {
  awk '/^MemAvailable:/ { printf "%d", $2 / 1024 }' /proc/meminfo
}

count_lines() { # PATTERN FILE -> number of matching lines (0 when the file is missing)
  local n
  n=$(grep -aciE "$1" "$2" 2>/dev/null) || true
  echo "${n:-0}"
}

# One line per OOM kill in a Linux guest's kernel log: "Out of memory: Killed process 123 (python3) ..."
OOM_PATTERN='killed process'
KILLED_PATTERN='result=killed'


# ---------------------------------------------------------------------------

boot_fail() {
  die "$1
       MicroVMs started before this one are still running. Stop them with: bash $0 down"
}

boot_vm() {
  local i=$1 id mem profile seed dir sock pid boot_args spec
  id=$(printf 'vm-%04d' "$i")
  spec=$(vm_spec "$(spec_index "$i")")
  mem=${spec% *}
  profile=${spec#* }
  seed=$((10 + $(spec_index "$i")))
  dir="$RUN/$id"
  sock="$dir/api.sock"
  mkdir -p "$dir"
  rm -f "$sock"
  cp --sparse=always "$ROOTFS_BASE" "$dir/rootfs.ext4"
  : >"$dir/firecracker.log"

  # setsid: the microVM keeps running after you leave the shell. Its stdout is the
  # guest's serial console; stdin is /dev/null so nothing can type into the guest.
  setsid "$FC_BIN" --api-sock "$sock" --id "$id" </dev/null >"$dir/serial.log" 2>&1 &

  local tries=0
  until [ -S "$sock" ]; do
    tries=$((tries + 1))
    if [ "$tries" -ge 50 ]; then
      tail -n 20 "$dir/serial.log" >&2 || true
      boot_fail "$id: no API socket at $sock after 5 seconds; Firecracker's output is above (full log $dir/serial.log)"
    fi
    sleep 0.1
  done
  pid=$(fc_pid_for_sock "$sock")
  [ -n "$pid" ] || boot_fail "$id: the API socket exists but no Firecracker process serves it"
  echo "$pid" >"$dir/pid"
  # Recorded before configuring, so that 'down' can stop it even if a step below fails.
  echo "$id $mem $profile $seed" >>"$RUN/vms.txt"

  boot_args="console=ttyS0 reboot=k panic=1 memoryos.vm=$id memoryos.profile=$profile memoryos.seed=$seed"
  if [ "$ARCH" = aarch64 ]; then boot_args="keep_bootcon $boot_args"; fi

  api PUT "$sock" /logger "$(jq -cn --arg p "$dir/firecracker.log" \
    '{log_path: $p, level: "Info", show_level: true, show_log_origin: false}')" >/dev/null ||
    boot_fail "$id: logger setup failed"
  api PUT "$sock" /boot-source "$(jq -cn --arg k "$KERNEL" --arg a "$boot_args" \
    '{kernel_image_path: $k, boot_args: $a}')" >/dev/null || boot_fail "$id: boot source rejected"
  api PUT "$sock" /drives/rootfs "$(jq -cn --arg p "$dir/rootfs.ext4" \
    '{drive_id: "rootfs", path_on_host: $p, is_root_device: true, is_read_only: false}')" >/dev/null ||
    boot_fail "$id: root drive rejected"
  api PUT "$sock" /machine-config "$(jq -cn --argjson c "$VCPUS" --argjson m "$mem" \
    '{vcpu_count: $c, mem_size_mib: $m}')" >/dev/null || boot_fail "$id: machine config rejected"
  api PUT "$sock" /balloon '{"amount_mib": 0, "deflate_on_oom": true, "stats_polling_interval_s": 1}' >/dev/null ||
    boot_fail "$id: balloon rejected"
  api PUT "$sock" /actions '{"action_type": "InstanceStart"}' >/dev/null ||
    boot_fail "$id: InstanceStart failed; see $dir/firecracker.log and $dir/serial.log"

  printf '%s  %5s MiB  %-14s seed %-3s  pid %-7s  socket %s\n' "$id" "$mem" "$profile" "$seed" "$pid" "$sock"
}

cmd_up() {
  local n=${1:-4} i total=0 avail spec
  [[ "$n" =~ ^[0-9]+$ ]] && [ "$n" -ge 1 ] && [ "$n" -le "$MAX_VMS" ] || die "N must be 1 to $MAX_VMS, got '$n'"
  [[ "$VCPUS" =~ ^[0-9]+$ ]] && [ "$VCPUS" -ge 1 ] || die "VCPUS must be a positive whole number"
  [ -z "$VM_MEM_MIB" ] || [[ "$VM_MEM_MIB" =~ ^[0-9]+$ ]] || die "VM_MEM_MIB must be a whole number of MiB"
  [[ "$PAIRS" =~ ^[0-9]+$ ]] || die "PAIRS must be a whole number, got '$PAIRS'"
  [ "$PAIRS" -eq 0 ] || [ "$n" -eq $((2 * PAIRS)) ] || die "PAIRS=$PAIRS needs exactly $((2 * PAIRS)) microVMs, got $n"
  case $PAIR_LAYOUT in
    blocks) ;;
    interleaved)
      [ "$PAIRS" -gt 0 ] ||
        die "PAIR_LAYOUT=interleaved needs PAIRS=K as well, for example: PAIRS=4 PAIR_LAYOUT=interleaved bash $0 up 8"
      ;;
    *) die "PAIR_LAYOUT must be blocks or interleaved, got '$PAIR_LAYOUT'" ;;
  esac
  need curl jq setsid pgrep cp awk seq
  load_env
  ensure_kvm
  ! any_running || die "microVMs from the last 'up' are still running. Run: bash $0 down"

  # Keep the logs of the previous run, drop its disk copies. The folder is named
  # after the time that run started, so its logs are easy to match to its CSV.
  if [ -d "$RUN" ] && [ -n "$(ls -A "$RUN" 2>/dev/null)" ]; then
    local keep started
    started=$(cat "$RUN/started_utc" 2>/dev/null || true)
    if [ -n "$started" ]; then
      keep="$LAB_DIR/results/run-started-$started"
    else
      keep="$LAB_DIR/results/run-archived-$(date -u +%Y%m%dT%H%M%SZ)"
    fi
    mkdir -p "$keep"
    for d in "$RUN"/vm-*; do
      [ -d "$d" ] || continue
      mkdir -p "$keep/$(basename "$d")"
      cp "$d"/*.log "$keep/$(basename "$d")/" 2>/dev/null || true
    done
    cp "$RUN/vms.txt" "$RUN/started_utc" "$keep/" 2>/dev/null || true
    rm -rf "$RUN"
    note "Logs of the previous run were kept in $keep"
  fi
  mkdir -p "$RUN"
  date -u +%Y%m%dT%H%M%SZ >"$RUN/started_utc"

  for i in $(seq 1 "$n"); do
    spec=$(vm_spec "$(spec_index "$i")")
    total=$((total + ${spec% *}))
  done
  avail=$(host_available_mib)
  note "Booting $n microVMs: $total MiB allocated in total; this Linux VM has $avail MiB available."
  if [ "$total" -gt "$avail" ]; then
    note "WARNING: the microVMs are allocated more memory than is available (overcommit)."
    note "Firecracker only backs memory a guest touches, so they will boot, but if every guest"
    note "uses its full allocation at once, this Linux VM runs out of memory and its OOM killer"
    note "may kill a Firecracker process. That is the risk MemoryOS is meant to manage."
  fi
  note "Firecracker $FC_VERSION, kernel $(basename "$KERNEL"), $VCPUS vCPU each"
  note ""

  for i in $(seq 1 "$n"); do
    boot_vm "$i"
  done

  note ""
  note "Guests take a few seconds to boot. Then:"
  note "  bash $0 status"
  note "  tail -f $RUN/vm-0001/serial.log"
}

cmd_down() {
  local id pid tries
  for id in $(vm_ids); do
    pid=$(vm_pid "$id")
    if [ -n "$pid" ]; then
      kill -TERM "$pid" 2>/dev/null || true
      tries=0
      while kill -0 "$pid" 2>/dev/null && [ "$tries" -lt 50 ]; do
        sleep 0.1
        tries=$((tries + 1))
      done
      if kill -0 "$pid" 2>/dev/null; then kill -KILL "$pid" 2>/dev/null || true; fi
      echo "$id: stopped (pid $pid)"
    else
      echo "$id: was not running"
    fi
    rm -f "$RUN/$id/api.sock"
  done
  echo "Logs are still in $RUN/<vm>/serial.log and firecracker.log; the next 'up' moves them to $LAB_DIR/results/."
}

# One sample for one microVM, as comma-separated values (see CSV_HEADER).
CSV_HEADER="time_utc,epoch_s,vm_id,allocated_mib,fc_rss_mib,balloon_target_mib,balloon_actual_mib,guest_total_mib,guest_available_mib,guest_free_mib,major_faults_total,oom_kill_total,serial_oom_kills,killed_steps,host_available_mib"

sample_vm() { # ID EPOCH TIME HOST_AVAILABLE
  local id=$1 epoch=$2 when=$3 host_avail=$4 pid rss stats fields
  pid=$(vm_pid "$id")
  rss=""
  [ -z "$pid" ] || rss=$(rss_mib "$pid")
  stats=""
  if [ -n "$pid" ]; then
    stats=$(api GET "$RUN/$id/api.sock" /balloon/statistics 2>/dev/null) || stats=""
  fi
  if [ -n "$stats" ]; then
    fields=$(printf '%s' "$stats" | jq -r '[
      .target_mib, .actual_mib,
      (if .total_memory then (.total_memory / 1048576 | floor) else "" end),
      (if .available_memory then (.available_memory / 1048576 | floor) else "" end),
      (if .free_memory then (.free_memory / 1048576 | floor) else "" end),
      (.major_faults // ""), (.oom_kill // "")
    ] | map(tostring) | join(",")')
  else
    fields=",,,,,,"
  fi
  printf '%s,%s,%s,%s,%s,%s,%s,%s,%s\n' "$when" "$epoch" "$id" "$(vm_field "$id" 2)" "$rss" "$fields" \
    "$(count_lines "$OOM_PATTERN" "$RUN/$id/serial.log")" \
    "$(count_lines "$KILLED_PATTERN" "$RUN/$id/serial.log")" "$host_avail"
}

cmd_status() {
  local id pid rss stats line guest_line
  need curl jq awk
  [ -f "$RUN/vms.txt" ] || die "no microVMs have been started (no $RUN/vms.txt). Run: bash $0 up 4"
  printf '%-8s %-14s %6s %8s %8s %8s %9s %9s %5s %6s\n' \
    VM PROFILE ALLOC FC_RSS BAL_TGT BAL_ACT G_TOTAL G_AVAIL OOMS KILLED
  for id in $(vm_ids); do
    pid=$(vm_pid "$id")
    if [ -z "$pid" ]; then
      printf '%-8s %-14s %6s  not running (see %s)\n' "$id" "$(vm_field "$id" 3)" "$(vm_field "$id" 2)" "$RUN/$id/serial.log"
      continue
    fi
    rss=$(rss_mib "$pid")
    stats=$(api GET "$RUN/$id/api.sock" /balloon/statistics 2>/dev/null) || stats='{}'
    line=$(printf '%s' "$stats" | jq -r '[
      (.target_mib // "-"), (.actual_mib // "-"),
      (if .total_memory then (.total_memory / 1048576 | floor) else "-" end),
      (if .available_memory then (.available_memory / 1048576 | floor) else "-" end)
    ] | map(tostring) | join(" ")')
    # shellcheck disable=SC2086 # four words
    printf '%-8s %-14s %6s %8s %8s %8s %9s %9s %5s %6s\n' "$id" "$(vm_field "$id" 3)" "$(vm_field "$id" 2)" "$rss" $line \
      "$(count_lines "$OOM_PATTERN" "$RUN/$id/serial.log")" \
      "$(count_lines "$KILLED_PATTERN" "$RUN/$id/serial.log")"
  done
  echo
  echo "All memory columns in MiB. FC_RSS: the Firecracker process's resident memory on this Linux VM."
  echo "BAL_TGT/BAL_ACT: balloon target and actual size. G_TOTAL/G_AVAIL: the guest's MemTotal and"
  echo "MemAvailable as its balloon driver reports them ('-' until the first report, about 1 s after boot)."
  echo "OOMS: OOM lines in the guest's serial log. KILLED: workload steps that were killed."
  echo "This Linux VM: $(host_available_mib) MiB available."
  echo
  echo "The guests' own view, from their serial logs (latest line each):"
  for id in $(vm_ids); do
    guest_line=$(grep -a 'memoryos-meminfo' "$RUN/$id/serial.log" 2>/dev/null | tail -n 1) || true
    echo "  ${guest_line:-$id: no memoryos-meminfo line yet (the guest may still be booting)}"
  done
}

cmd_balloon() {
  local id=${1:-} mib=${2:-} alloc sock i stats
  [ -n "$id" ] && [ -n "$mib" ] || die "usage: $0 balloon VM_ID MIB   (for example: $0 balloon vm-0001 256)"
  need curl jq
  [[ "$mib" =~ ^[0-9]+$ ]] || die "MIB must be a whole number"
  [ -n "$(vm_pid "$id")" ] || die "$id is not running"
  alloc=$(vm_field "$id" 2)
  [ "$mib" -le "$alloc" ] || die "$id has $alloc MiB; a balloon of $mib MiB is larger than the VM"
  sock="$RUN/$id/api.sock"
  echo "Before:"
  api GET "$sock" /balloon/statistics | jq -c '{target_mib, actual_mib, total_mib: ((.total_memory // 0) / 1048576 | floor), available_mib: ((.available_memory // 0) / 1048576 | floor)}'
  echo "Firecracker RSS: $(rss_mib "$(vm_pid "$id")") MiB"
  echo "PATCH /balloon {\"amount_mib\": $mib}"
  api PATCH "$sock" /balloon "{\"amount_mib\": $mib}" >/dev/null || die "the balloon change was rejected"
  for i in $(seq 1 15); do
    sleep 1
    stats=$(api GET "$sock" /balloon/statistics) || continue
    printf '%2ss  ' "$i"
    printf '%s' "$stats" | jq -c '{target_mib, actual_mib, available_mib: ((.available_memory // 0) / 1048576 | floor)}' | tr -d '\n'
    printf '  fc_rss_mib=%s\n' "$(rss_mib "$(vm_pid "$id")")"
  done
  echo "Compare with the guest's own view: grep memoryos-meminfo $RUN/$id/serial.log | tail -n 3"
}

cmd_watch() {
  local every=${1:-5} file=${2:-$LAB_DIR/results/watch-$(date -u +%Y%m%dT%H%M%SZ).csv} id epoch when host_avail
  need curl jq awk
  [[ "$every" =~ ^[0-9]+$ ]] && [ "$every" -ge 1 ] || die "SECONDS must be a whole number, 1 or more"
  [ -f "$RUN/vms.txt" ] || die "no microVMs have been started. Run: bash $0 up 4"
  mkdir -p "$(dirname "$file")"
  # Never append: two runs in one file would be summarised as one run.
  if [ -s "$file" ]; then
    die "$file already has data. watch writes each run to a new file, so that two runs are
       never mixed in one summary. Use a new name, for example:
       bash $0 watch $every $(dirname "$file")/$(basename "$file" .csv)-$(date -u +%Y%m%dT%H%M%SZ).csv
       (or leave FILE out to get a time-stamped name in $LAB_DIR/results/)"
  fi
  echo "$CSV_HEADER" >"$file"
  note "Writing one row per microVM every $every s to $file. Stop with Ctrl-C."
  trap 'note "Stopped. Summarise with: bash $0 summary $file"; exit 0' INT TERM
  while :; do
    epoch=$(date -u +%s)
    when=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    host_avail=$(host_available_mib)
    for id in $(vm_ids); do
      sample_vm "$id" "$epoch" "$when" "$host_avail" >>"$file"
    done
    sleep "$every"
  done
}

cmd_summary() {
  local file=${1:-}
  [ -n "$file" ] && [ -f "$file" ] || die "usage: $0 summary FILE.csv (a file written by watch)"
  need awk
  awk -F, '
    NR == 1 { next }
    {
      t = $2; vm = $3
      if (!(t in seen)) { seen[t] = 1; order[++n] = t }
      alloc[t] += $4; rss[t] += $5; bal[t] += $7; host[t] = $15
      if ($5 == "" || $7 == "") missing++
      if ($9 != "" && (!(vm in gmin) || $9 + 0 < gmin[vm])) gmin[vm] = $9 + 0
      if (!(vm in first_ooms)) { first_ooms[vm] = $13 + 0; first_killed[vm] = $14 + 0; vms[++nv] = vm }
      last_ooms[vm] = $13 + 0; last_killed[vm] = $14 + 0
      if ($12 != "") { if (!(vm in first_ok)) first_ok[vm] = $12 + 0; last_ok[vm] = $12 + 0 }
    }
    END {
      if (n == 0) { print "no samples in the file"; exit 1 }
      for (i = 1; i <= n; i++) {
        t = order[i]
        sum_rss += rss[t]; sum_bal += bal[t]; sum_alloc += alloc[t]
        if (i == 1 || rss[t] > max_rss) max_rss = rss[t]
        if (i == 1 || host[t] < min_host) min_host = host[t]
      }
      printf "samples: %d, over %d seconds\n", n, order[n] - order[1]
      if (missing) printf "WARNING: %d rows had no reading (VM stopped or API not answering); they count as 0 below\n", missing
      printf "allocated to the microVMs (mean):          %8.0f MiB\n", sum_alloc / n
      printf "Firecracker RSS, all microVMs (mean):      %8.0f MiB\n", sum_rss / n
      printf "Firecracker RSS, all microVMs (peak):      %8.0f MiB\n", max_rss
      printf "held by balloons, all microVMs (mean):     %8.0f MiB\n", sum_bal / n
      printf "lowest MemAvailable of this Linux VM:      %8.0f MiB\n", min_host
      oom = 0; killed = 0; okc = 0; have_ok = 0
      for (j = 1; j <= nv; j++) {
        vm = vms[j]
        oom += last_ooms[vm] - first_ooms[vm]; killed += last_killed[vm] - first_killed[vm]
        low = ((vm in gmin) ? gmin[vm] : "n/a")
        stat = ((vm in first_ok) ? (last_ok[vm] - first_ok[vm]) : "n/a")
        if (vm in first_ok) { okc += last_ok[vm] - first_ok[vm]; have_ok = 1 }
        printf "  %s: lowest guest MemAvailable %s MiB, OOM kills (serial log) %d, OOM kills (balloon stats) %s, killed workload steps %d\n",
          vm, low, last_ooms[vm] - first_ooms[vm], stat, last_killed[vm] - first_killed[vm]
      }
      printf "guest OOM kills in the serial logs:        %8d\n", oom
      if (have_ok) printf "guest OOM kills in the balloon statistics: %8d\n", okc
      else print "guest OOM kills in the balloon statistics:      n/a (guest kernel older than 6.12)"
      printf "workload steps killed:                     %8d\n", killed
    }
  ' "$file"
}

cmd_agent_config() {
  local url=${1:-} host=${2:-fc-lab} range=${3:-} first=1 last=999999 pick="" insecure=false n
  local -a picked=()
  # The VMs: a range FIRST-LAST (pick stays empty) or a comma list (pick holds it).
  if [ -n "$range" ]; then
    if [[ "$range" =~ ^([0-9]+)-([0-9]+)$ ]]; then
      first=${BASH_REMATCH[1]}
      last=${BASH_REMATCH[2]}
    elif [[ "$range" =~ ^[0-9]+(,[0-9]+)*$ ]]; then
      pick=$range
      IFS=, read -r -a picked <<<"$pick"
    else
      die "the VMs must be a range such as 5-8 or a comma list such as 1,3,5,7, got '$range'"
    fi
  fi
  need jq
  [ -n "$url" ] || die "usage: $0 agent-config CONSOLE_URL [HOST_NAME], for example: $0 agent-config http://127.0.0.1:8000 fc-lab"
  [ -f "$RUN/vms.txt" ] || die "no microVMs have been started (no $RUN/vms.txt). Run: bash $0 up 4"
  # A listed VM that the last 'up' did not boot is a typo; a config without it would hide that.
  for n in ${picked[@]+"${picked[@]}"}; do
    awk -v n="$n" 'substr($1, 4) + 0 == n + 0 { found = 1 } END { exit !found }' "$RUN/vms.txt" ||
      die "VM $n is not one of the microVMs in $RUN/vms.txt"
  done
  case $url in
    https://*) ;;
    http://127.0.0.1:* | http://127.0.0.1 | http://localhost:* | http://localhost | http://\[::1\]:* | http://\[::1\]) ;;
    http://*)
      insecure=true
      note "NOTE: $url is plain http to a host that is not local, so the config sets \"allow_insecure_http\": true."
      note "      The agent key will cross Lima's virtual network unencrypted. Fine for this lab, not for production."
      ;;
    *) die "CONSOLE_URL must start with http:// or https://" ;;
  esac
  awk -v first="$first" -v last="$last" -v pick="$pick" '
    BEGIN { if (pick != "") { np = split(pick, p, ","); for (k = 1; k <= np; k++) want[p[k] + 0] = 1 } }
    {
      i = substr($1, 4) + 0
      if (pick != "") keep = (i in want); else keep = (i >= first && i <= last)
      if (keep) print $1, $2, $3
    }' "$RUN/vms.txt" | jq -R -s \
    --arg url "$url" --arg host "$host" --arg run "$RUN" --argjson insecure "$insecure" '
    {
      console_url: $url,
      host_name: $host,
      interval_seconds: 10,
      vms: [ split("\n")[] | select(length > 0) | split(" ") |
             { vm_id: .[0], api_socket: ($run + "/" + .[0] + "/api.sock"),
               allocated_mib: (.[1] | tonumber), workload: .[2] } ],
      failsafe: { enabled: true, after_seconds: 60, guest_min_available_mib: 128,
                  step_mib: 256, host_min_available_mib: 1024 }
    } + (if $insecure then { allow_insecure_http: true } else {} end)'
}

case "${1:-}" in
  up) shift; cmd_up "$@" ;;
  down) cmd_down ;;
  status) cmd_status ;;
  balloon) shift; cmd_balloon "$@" ;;
  watch) shift; cmd_watch "$@" ;;
  summary) shift; cmd_summary "$@" ;;
  agent-config) shift; cmd_agent_config "$@" ;;
  -h | --help | help | "") usage ;;
  *) usage >&2; die "unknown command '$1'" ;;
esac
