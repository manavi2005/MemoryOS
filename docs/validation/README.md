# Is it real? What is proven, simulated, measured, and untested

MemoryOS makes claims about memory, latency, and risk. This page sorts each claim by
how strong its evidence is, so nobody mistakes a simulation for a measurement.

## Four levels of evidence

| Level | What it means here | Examples |
|---|---|---|
| **Proven** | Holds by mathematics or by construction, on any data | Adaptive conformal calibration keeps the long-run miss rate near the target for any sequence of forecasts (Gibbs and Candes, 2021). The database rejects out-of-range policies (26 of 26 constraint checks). The compiler never saves without human confirmation. |
| **Simulated** | Measured in the digital twin, whose workloads and latency model are assumptions | Memory reclaimed, density, p99 inflation, emergency deflates in `docs/evaluation/`. |
| **Measured on a real kernel** | Real Linux memory management, real programs, real counters | The cgroup lab below. |
| **Not tested yet** | Needs hardware or setup this project has not run | Real Firecracker microVMs and balloon timing, multi-host fleets, real tenant traffic. |

## Why the simulation alone is not enough

The twin's workload generators and its latency model were written by the same
project that wrote MemoryOS. A strategy can look good in a simulator because the
simulator shares its assumptions. Two independent checks address that:

1. **Real traces the model never saw.** Working-set traces recorded from real
   programs on a real kernel are replayed through the forecaster and calibration.
   If the realised miss rate still tracks the risk budget, the guarantee does not
   depend on the twin's generators.
2. **A real closed loop.** MemoryOS sets real kernel memory limits on real
   programs every tick, and the kernel and the programs report what that cost.

## Real-kernel lab results

Eight real programs (pandas ETL, numpy model serving, a request handler, a build,
bursty sandbox tool runs, a leak, a file-cache reader) ran in containers on a real
Linux kernel. MemoryOS, with a forecaster trained only on simulated data, set each
container's real soft memory limit (`memory.high`) every 2 seconds. The same
schedule ran under static allocation and a reactive balloon. Then an independent
review audited the measurement code and reran the lab: a static-versus-static noise
check, two more workload seeds, and a fairness run. Its verdict is in
[cgroup-lab/verdict.md](cgroup-lab/verdict.md). This summary uses its wording.

**What held up**

- **Less harm than a reactive balloon, at every seed.** MemoryOS caused 3.5x to 13x
  less kernel memory-stall time and 3x to 10x fewer squeezed container-ticks, while
  lowering memory limits by 86% to 95% as much. The direction repeats; the size
  varies a lot between seeds.
- **The reactive balloon hurts real programs beyond noise.** ETL jobs p95 8x to 14x
  slower, sandbox tool runs 1.1x to 1.4x, build compiles p99 13x to 20x.
- **The risk budget is roughly met on real programs.** Closed-loop forecast misses
  were 1.85%, 3.27%, and 2.24% at three seeds against a 2% budget (pooled 2.28%).
  Replaying five real traces open loop, calibrated bounds stayed within the 2%, 5%,
  and 10% budgets on every trace. The raw forecast, before calibration, missed 12.5%
  to 19.9% at a nominal 10%, which is why the calibration layer exists.

**What did not hold up, or was a measurement error**

- **MemoryOS is not harmless.** At two of three seeds it slowed ETL jobs about 5x at
  p95, and individual forecast misses showed up as single slow operations (one build
  step 25x, one model load 4.5x, two sandbox runs 1.4x and 1.8x).
- **It hurts page-cache-heavy programs.** The file reader's p95 rose 4x to 5x at every
  seed. On this kernel the reader's re-read cache is counted as inactive, so the
  working-set estimate misses it and the limit evicts it. Kernel stall time barely
  registers this harm. A page-cache refault signal has been added to the lab to
  catch it; it has not been rerun yet.
- **Most of the "lowered limit" was headroom nobody used.** Memory actually in use fell
  only about 0.3 GiB under either controller, nearly all of it the reader's cache.
  Containers do not reserve memory the way a VM guest does, so this lab cannot show
  VM-style memory savings.
- **OOM safety was not shown.** Every run, static included, ended early when the
  sandbox container was OOM-killed by an oversized FFT in the lab's own workload, and
  the lab's OOM counter could not see a container that had exited. Both bugs are fixed
  in `validation/cgroup_lab/`; the corrected lab has not been rerun at full length.
- **The baseline was weak.** The reactive balloon has no memory of bursts. The stronger
  pressure-feedback baseline is now in the lab but was not part of these runs.

**The real agent, end to end.** The standalone host agent
(`agent/memoryos_agent.py`, simulate mode for its VMs) posted telemetry to the console
over HTTP with a real key for about 200 intervals. With no certified policy the console
held every VM at its allocation. Policy CI then refused two policies on this host's
recorded data (one over the latency budget, one over its miss-rate limit) and passed a
third. Once that policy was active, the agent received and applied reclaim targets of
2.5 to 3.8 GiB, handed memory back when host pressure spiked, and every decision was
logged with its reason.

Full tables and charts: [cgroup-lab/README.md](cgroup-lab/README.md). Code:
`validation/cgroup_lab/` (rerun with `python validation/cgroup_lab/run_lab.py`
then `python validation/cgroup_lab/analyze.py`; needs Docker).

## How to test on real Firecracker microVMs

This Mac (Apple M4 Pro) supports nested virtualization, so a Lima Linux VM can
expose `/dev/kvm` and run Firecracker. The step-by-step lab, with scripts, is in
[firecracker-lab.md](firecracker-lab.md). It needs downloads (a Linux image,
the Firecracker binary, a guest kernel and root file system), which have not been
run on this machine yet.

## Does it apply to full VMs?

Yes, with an adapter per hypervisor. The engine outputs one target limit per VM;
how that limit is applied differs (virtio-balloon through QEMU or libvirt, Cloud
Hypervisor's balloon, Hyper-V dynamic memory, cgroups for containers). The
forecaster normalises by allocation and calibration adapts online, so VM size does
not matter to the model. Details and caveats: [full-vms.md](full-vms.md).
