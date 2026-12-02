# Container lab: MemoryOS on Docker containers (cgroup v2)

The same agent, Console, Policy CI and safety rails that drive Firecracker
balloons can drive the memory limits of Docker containers on a cgroup v2 node.
This folder runs that on the colima VM of a Mac: a few workload containers with
seeded memory schedules, the privileged helper the agent reads and writes
cgroups through, and a runbook for the Console.

**What to say about it.** On containers MemoryOS is a calibrated sizer. Lowering
`memory.high` makes the kernel reclaim the container's page cache and, if the
container stays above the limit, throttle it. Without swap or zswap (the colima
VM has none) it does not free anonymous memory, so it does not hand back memory
a program holds. The gain is how tightly containers can be sized at a stated
risk, plus cold page cache taken back. It is not a balloon, and the gap between
`memory.max` and `memory.high` is a tighter size, not freed memory.

How the agent maps a container onto the Console's VM fields, and its config,
are in [agent/README.md, "Containers (cgroup v2)"](../../agent/README.md#containers-cgroup-v2).

## Safety rules built in

- Every workload container is started with `--memory` and the same
  `--memory-swap`, so its `memory.max` is a hard ceiling. The agent writes only
  `memory.high`, a soft limit: the kernel throttles a container above it and
  never kills it for it. `memory.max` is never changed.
- `lab.py up` refuses to start more than 3 GiB of `memory.max` in all. The
  default colima VM has about 7.9 GiB and also runs `flink-jobmanager` and
  `flink-taskmanager`. With at most 3 GiB of containers, the lab cannot push that
  VM into a global OOM, where the kernel would kill the largest process,
  probably a Flink JVM.
- Every container the lab starts carries the label `memoryos.lab=container_lab`,
  and `lab.py down` removes only those. Nothing else on that Docker is touched.
- Nothing is downloaded. Containers start with `--pull=never` from
  `research-flink-py:latest`, which is already on this Mac (pass `--image` for
  another local image with `python3`).
- The helper is privileged and shares the host's cgroup namespace
  (`--cgroupns=host`), because it has to write other containers' cgroup files.
  It accepts only full 64-character container ids and writes only `memory.high`.
  It exists only while the lab is up.
- Overcommit experiments (the sum of `memory.max` above the VM's memory) belong
  in a separate colima profile you start yourself, for example
  `colima start --profile memoryos-demo --cpu 4 --memory 6`, never in the default one.

## Files

| File | What it does |
|---|---|
| `workload.py` | Runs in each container: the seven profiles of `validation/firecracker_lab/guest_workload.sh`, ported to Python, on a time-anchored planned clock, sized as a share of the container's `memory.max`. `--plan N` previews a schedule without allocating. |
| `lab.py` | `up`, `status`, `config`, `release` and `down` for the lab's containers and the helper. |
| `scratch_check.py` | The short live check against a scratch copy of the Console, described below. |

The workloads (`lab.py up` starts the first five by default, 3072 MiB in all;
pick others with `--only`, within the 3 GiB cap):

| Container | Profile | Seed | memory.max | Cold page cache |
|---|---|---|---|---|
| `memoryos-ct-web` | web | 11 | 640 MiB | none |
| `memoryos-ct-batch` | batch | 12 | 768 MiB | 40% |
| `memoryos-ct-model` | ml_inference | 13 | 640 MiB | none |
| `memoryos-ct-sandbox` | agent_sandbox | 15 | 512 MiB | none |
| `memoryos-ct-parked` | idle | 16 | 512 MiB | 60% |
| `memoryos-ct-build` | ci_build | 14 | 640 MiB | none |
| `memoryos-ct-leaky` | leaky | 17 | 640 MiB | none |

The memory in the schedules is anonymous memory that is really written. Two
containers also write a file once at start and never read it again, like a log
or a downloaded artifact. That clean, inactive page cache is the only memory a
lower `memory.high` can take back in this VM. `--no-cold-cache` leaves it out.
The schedules use Python's random generator, so a seed gives a different (but
repeatable) schedule than the bash script in the Firecracker guests.
`--speed N` divides every duration by N; a run at `--speed 4` shows a whole
batch cycle in a few minutes, and its shape is compressed by 4.

## Runbook: the real Console

Run from the repository root. The Console is yours on `http://127.0.0.1:8000`;
nothing here starts, stops or migrates it. colima must already be running with
its default profile (`docker ps` works and lists the Flink containers).

1. **Start the lab.**

   ```sh
   python3 validation/container_lab/lab.py up            # add --speed 4 for a short demo
   python3 validation/container_lab/lab.py status        # memory.max, memory.high, usage per container
   ```

   Every `memory.high` reads `max`.

2. **Create the host in the Console.** Hosts, Add host, Host type "Real host
   (runs the MemoryOS agent)", name `ct-a-managed`, total memory 8 GiB. Create it
   and copy the agent key it shows once.

3. **Write the agent config** (it holds no secret; keep it outside the repository):

   ```sh
   python3 validation/container_lab/lab.py config --console-url http://127.0.0.1:8000 \
     --host-name ct-a-managed --interval 5 --out ~/memoryos-ct-agent.json
   ```

4. **Collect history with a dry run** of at least 60 reports (5 minutes at 5 s),
   so Policy CI has something to replay. A dry run posts readings and never
   writes `memory.high`:

   ```sh
   MEMORYOS_AGENT_KEY='mos_...' python3 agent/memoryos_agent.py --config ~/memoryos-ct-agent.json --dry-run
   ```

   The host page now shows the platform "Containers (cgroup v2)" and five VMs,
   `ct-web` to `ct-parked`, with samples. Stop it with Ctrl-C.

5. **Certify and activate a policy** for `ct-a-managed` in Policies (risk budget
   2%): run Policy CI on the host's history, then activate it with your own click.

6. **Go live:** the same command without `--dry-run`.

7. **What to show.**
   - The agent's log: `ct-parked: memory.high max -> 384 MiB ...` with the
     Console's reason, and the summary line `limits ... (N below memory.max)`.
   - `lab.py status`: for `ct-parked` and `ct-batch`, `memory.current` falls
     while `anon` stays the same. That is cold page cache reclaimed, nothing more.
   - The batch job: when it starts under a lowered limit, the kernel takes the
     rest of its cache and throttles it, the Console sees the squeeze, and the
     limit goes back to `max` on the next report (`backoff: squeezed`). Say that
     this is the risk of a tighter size.
   - The calibrated bound per container (`forecast_upper_mib` on each sample)
     against its `memory.max`: the sizing a 2% risk budget would allow.
   - Ctrl-C on the agent: `ct-...: memory.high set back to max on exit` for each
     container it limited, then `lab.py status` shows `max` everywhere.

8. **Clean up:**

   ```sh
   python3 validation/container_lab/lab.py down          # releases, then removes only the lab's containers
   ```

   Revoke the agent key in the Console when you are done with the host.

If the agent was killed with SIGKILL (no exit release),
`python3 validation/container_lab/lab.py release` sets every lab container's
`memory.high` back to `max`.

## The scratch check, and what it showed

`scratch_check.py` runs the whole path against a copy of the Console, never the
real one: it copies `db.sqlite3` read-only with SQLite's backup API, migrates
only the copy, points Django at it with `MEMORYOS_DB_PATH`, starts
`runserver 127.0.0.1:8010 --noreload` on it, creates the host
`ct-scratch-managed` with a host-scoped active policy (risk budget 2%, created
directly in the copy, without Policy CI) and a key, starts the lab, runs the agent,
stops it with SIGINT, checks every `memory.high` is `max` again, reads what the
copy stored, and removes the containers, the helper and the server. It refuses
port 8000 and the main database.

```sh
.venv/bin/python validation/container_lab/scratch_check.py --workdir /tmp/ct-check \
  --seconds 210 --interval 3 --speed 4
```

One run on 2 December 2026 (colima default profile: Docker 29.5.2, cgroup v2,
kernel 6.8, 7,923 MiB, no swap; Flink running alongside), 5 containers with 3072
MiB of `memory.max`, 210 s at a 3 s interval, schedules at `--speed 4`:

- The Console stored the host with platform `containers`, the 5 containers as
  VMs, 70 reports with a sample for every container in each, and 12 controller
  decisions.
- `ct-parked` (512 MiB, anonymous 32 MiB, 307 MiB cold file): after the 3-report
  dwell the Console lowered `memory.high` to 384, then 256 MiB. `memory.current`
  fell from 348 to 231 MiB; anonymous memory stayed at 32 MiB. About 117 MiB of
  cold page cache was reclaimed.
- `ct-batch` (768 MiB, idle with 45 MiB anonymous and a 307 MiB cold file):
  `memory.high` went 640, 512, 384, then 269 MiB, and `memory.current` fell from
  362 to 244 MiB (about 118 MiB of cache). When its first job started (407 MiB),
  it was above the limit: the kernel dropped the rest of the cache and throttled
  it (0.21 s of memory stall, 971 `memory.events` high). Filling the job took
  0.41 s, against 0.20 s for a larger (506 MiB) fill later at `max`. The Console
  saw the squeeze and set `memory.high` back to `max` on the next report, then
  held it there (6 back-off decisions).
- `ct-web`, `ct-model` and `ct-sandbox` hold anonymous memory only and stayed at
  `max`: the engine lowers a limit only by memory resident beyond the working
  set, and they had none (see the known limits in the agent README).
- On SIGINT the agent set `memory.high` back to `max` on both containers it had
  limited, through the container backend, and exited with code 0.
- The node barely noticed. In the report where `ct-parked`'s cache went, the
  summed `memory.current` of the containers fell 118 MiB (1,412 to 1,294) but the
  node's used memory (MemTotal minus MemAvailable) fell 4 MiB (2,912 to 2,908);
  for `ct-batch` it was 118 MiB against 5 MiB. Clean page cache already counts
  as available, so reclaiming it frees little the kernel would not have given up
  anyway. This matches the earlier manual check (MemFree rose, MemAvailable
  barely moved).
- At the last report the calibrated bounds at 2% risk were 497 of 640 MiB (web),
  579 of 768 (batch), 413 of 640 (model), 224 of 512 (sandbox) and 42 of 512
  (parked). These come from 70 reports of compressed schedules: no miss rate was
  measured, so they show what the sizing view reports, not a validated size.

What this run does not show: it is one short run, with compressed schedules and
no static or A/A comparison; the host was not overcommitted, so nothing here
says how far a node can be packed at a stated risk; the only memory reclaimed was
cache the lab wrote on purpose; and pages of the Console that do not switch
labels on `Host.platform` show the gap between `memory.max` and `memory.high` in
balloon terms, which on containers means a lower limit, not freed memory.
