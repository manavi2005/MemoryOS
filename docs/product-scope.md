# MemoryOS: product scope

**MemoryOS: pack more microVMs per host, at a risk level you choose, checked against your own history before it goes live.**

## Problem

Platforms that run untrusted or short-lived code in Firecracker microVMs (AI
agent sandboxes, code interpreters, serverless and microVM hosting) give every VM
a fixed slice of RAM. Firecracker backs only the pages a guest has touched, so a
host can promise more memory than it has, and once CPU is oversubscribed, memory
decides how many VMs fit on a server. The hard part is knowing how far to go.
Nobody can see in advance how high each VM's touched memory will climb or when
tenants will burst together, and, unless free page reporting is turned on,
Firecracker on its own never hands back a page a guest touched once and no longer
uses, so a long-lived VM keeps costing the host its high point. Operators today
choose between two bad options: overcommit cautiously (low utilization, higher
cost per VM) or overcommit by hand and accept
out-of-memory kills and tail-latency spikes when bursts coincide. Linux and
Firecracker ship the mechanisms (balloon, free page reporting, pressure stall
information) but not the policy: how far to overcommit, how much to take back,
from which VM, how fast, and when to stop.

## Target users

Platform and infrastructure engineers who run fleets of Firecracker (or Cloud
Hypervisor) microVMs: AI agent sandbox companies, microVM hosting providers, and
smaller infrastructure providers without a dedicated memory-management team.

## Core value proposition

Operators set a **risk budget** ("a VM may run short in at most 2% of 10-second
intervals"), not raw headroom percentages. MemoryOS forecasts each VM's working
set, calibrates the forecast online so the miss rate tracks that budget even when
workloads drift, uses those forecasts to size overcommit (estimated in the digital
twin today; not yet tested on a real overcommitted host), uses the balloon to return
memory a guest touched and no longer needs, and refuses to activate any policy that
has not passed a replay of the host's own recorded traffic.

## Three core features

1. **Risk-budgeted reclaim with a live fleet console.** A small quantile
   forecaster plus adaptive conformal calibration sets each VM's balloon every
   10 seconds. The console shows fleet memory, per-host pressure, per-VM demand
   against limit and forecast bound, every controller decision with its reason,
   and safety alerts. Hosts are digital twins or real servers running the
   MemoryOS agent.
2. **Policy CI.** Describe a policy in plain English or fill a form. MemoryOS
   compiles the sentence into validated settings (shown as a diff, never applied
   without confirmation), replays the host's recorded telemetry plus a
   synchronized-burst and a drift scenario in the digital twin, and blocks
   activation unless every safety gate passes.
3. **Reproducible benchmarks.** Run the same seeded workload under static
   allocation, a reactive balloon, free page reporting, PSI-driven feedback, and
   MemoryOS. Compare memory reclaimed, effective density, p99 latency, OOM kills,
   and squeeze rate; read a plain-language summary whose numbers are checked
   against the data; export CSV or JSON. In the twin, memory held by a balloon
   counts as host memory freed; on a lazily-backed hypervisor such as Firecracker
   that is true only where the guest had touched it.

## How it differs from existing alternatives

| Alternative | Why an operator might still prefer MemoryOS |
|---|---|
| Static allocation | On Firecracker, memory a guest never touches already costs nothing, so a static host can be overcommitted, but nothing says how far is safe, and every page a guest touched stays charged to the host for the life of the VM. Without overcommit it is safe but holds fewer VMs. |
| Firecracker balloon by hand | A mechanism without a policy. MemoryOS is the policy. |
| Free page reporting | Returns pages the guest has freed, which overlaps with MemoryOS's second job (returning touched memory a guest no longer uses), and MemoryOS will probably run alongside it; the two have not yet been compared on real hardware. It cannot take back memory a guest still holds, such as page cache, and gives the host no warning when many VMs grow at once. |
| PSI-driven reclaim (Senpai, TMO) | Learns about a shortage after tenants feel it. MemoryOS forecasts ahead and states its miss rate. |
| ML recommenders (Google Autopilot) | Point recommendations without an online guarantee or a pre-deployment check. |

No competitor we found offers a stated, online-calibrated miss rate for memory
overcommit and reclaim together with replay-based certification of policy changes.

## Changes since the original proposal

- **The control surface changed from knobs to a risk budget.** The proposal
  described headroom and aggressiveness settings. Operators reason better about
  "how often can a VM run short" than about headroom percentages, and conformal
  calibration makes that number something the system can actually hold.
- **Policy CI was added.** Certification by replay was not in the proposal. It
  turns the digital twin from an evaluation tool into a product feature.
- **The digital twin became the primary test bed, then real systems followed.**
  Development hardware is a Mac, so most results come from the simulator, and
  every page says so. A cgroup lab then ran real programs on a real Linux kernel
  (on five recorded traces the calibrated bounds stayed within the 2%, 5% and 10%
  budgets). In Runs A and B on 1 December 2026 the host agent ran live against four
  real Firecracker microVMs (nested virtualization in a Lima Linux VM): it worked end
  to end with zero guest OOM kills, but mean host memory was 2.9% higher than
  static, so it saved nothing on average. Runs C and D then compared 4 static and
  4 managed microVMs side by side, once each way round. See
  [validation/firecracker-results.md](validation/firecracker-results.md).
- **The value proposition was sharpened by that test.** Firecracker backs only
  touched pages, so ballooning memory a guest never touched saves nothing. The
  defensible value is deciding how far a host can be overcommitted, from a
  forecast of each VM's touched-memory high point at a stated risk checked by
  Policy CI (today's forecaster predicts the peak 20 seconds ahead, not the
  touched-memory high point), and returning memory a long-lived guest touched and
  no longer uses. The controller changes that follow are implemented: never lower
  a limit, in one decision, by more than the memory the host has backed and the
  guest is not using (from each VM's Firecracker RSS), with hysteresis that is
  slow to take memory and quick to give it back, and a history reset when a guest
  reboots. Runs C and D tested them: on real Firecracker, MemoryOS cut host memory
  by about 25% under the rule written before the runs, but on this
  nested-virtualization host much of that came from slowing the managed guests to
  about 30% of the static guests' work and squeezing two of them to the edge; at
  equal work the saving is an estimated 7 to 19%, and the controller needs a
  working squeeze guard before production. What held up supports the second job:
  the controller left guests alone when nothing backed was unused, and returned
  touched memory when demand fell, while a static host stays at its high-water
  mark ([roadmap.md](roadmap.md),
  [validation/firecracker-results.md](validation/firecracker-results.md#runs-c-and-d-combined)).
- **The AI design became a hybrid.** A local forecaster runs on the 10-second hot
  path (a language model would be far too slow and costly there). Claude handles
  the two language tasks, policy compilation and explanations, behind validation,
  verification, and deterministic fallbacks.
- The screens otherwise follow the original wireframes: fleet overview, host
  detail, VM detail, policy configuration, benchmark runner, alerts, reports with
  AI summary, and settings, plus new compile and certification views.
