# MemoryOS: product scope

**MemoryOS: pack more microVMs per host, at a risk level you choose, proven on your own history before it goes live.**

## Problem

Platforms that run untrusted or short-lived code in Firecracker microVMs (AI
agent sandboxes, code interpreters, serverless and microVM hosting) give every VM
a fixed slice of RAM. Most VMs touch a fraction of it most of the time, and once
CPU is oversubscribed, memory decides how many VMs fit on a server. Operators
today choose between two bad options: leave memory idle (low utilization, higher
cost per VM) or overcommit by hand and accept out-of-memory kills and tail-latency
spikes when tenants burst together. Linux and Firecracker ship the mechanisms
(balloon, free page reporting, pressure stall information) but not the policy:
how much to take back, from which VM, how fast, and when to stop.

## Target users

Platform and infrastructure engineers who run fleets of Firecracker (or Cloud
Hypervisor) microVMs: AI agent sandbox companies, microVM hosting providers, and
smaller infrastructure providers without a dedicated memory-management team.

## Core value proposition

Operators set a **risk budget** ("a VM may run short in at most 2% of 10-second
intervals"), not raw headroom percentages. MemoryOS forecasts each VM's working
set, calibrates the forecast online so the miss rate tracks that budget even when
workloads drift, reclaims the rest through the balloon, and refuses to activate any
policy that has not passed a replay of the host's own recorded traffic.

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
   against the data; export CSV or JSON.

## How it differs from existing alternatives

| Alternative | Why an operator might still prefer MemoryOS |
|---|---|
| Static allocation | Wastes the memory MemoryOS reclaims; no risk at all, but no density either. |
| Firecracker balloon by hand | A mechanism without a policy. MemoryOS is the policy. |
| Free page reporting | Only returns pages the guest freed, and the host has no warning when many VMs grow at once. |
| PSI-driven reclaim (Senpai, TMO) | Learns about a shortage after tenants feel it. MemoryOS forecasts ahead and states its miss rate. |
| ML recommenders (Google Autopilot) | Point recommendations without an online guarantee or a pre-deployment check. |

No competitor we found offers a stated, online-calibrated miss rate for memory
reclaim together with replay-based certification of policy changes.

## Changes since the original proposal

- **The control surface changed from knobs to a risk budget.** The proposal
  described headroom and aggressiveness settings. Operators reason better about
  "how often can a VM run short" than about headroom percentages, and conformal
  calibration makes that number something the system can actually hold.
- **Policy CI was added.** Certification by replay was not in the proposal. It
  turns the digital twin from an evaluation tool into a product feature.
- **The digital twin became the primary test bed.** Development hardware is
  macOS without KVM, so every result in this repository comes from the simulator,
  and every page says so. The Linux host agent is written against the Firecracker
  API and tested in its simulate mode; it has not yet run on a live Firecracker host.
- **The AI design became a hybrid.** A local forecaster runs on the 10-second hot
  path (a language model would be far too slow and costly there). Claude handles
  the two language tasks, policy compilation and explanations, behind validation,
  verification, and deterministic fallbacks.
- The screens otherwise follow the original wireframes: fleet overview, host
  detail, VM detail, policy configuration, benchmark runner, alerts, reports with
  AI summary, and settings, plus new compile and certification views.
