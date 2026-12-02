# Capacity advisor

The capacity advisor answers one question for a pool of hosts: how far can these
hosts overcommit memory at a risk I choose, and what is that worth?

**Observe only: it changes nothing on your hosts.** It reads the memory history
the Console already stores (one sample per VM every 10 seconds) and writes
nothing back: no balloon, limit, policy or sample moves. Reading history works
with any hypervisor. The answer only means something where unused guest memory
can actually be shared; hugepage-backed guests reserve their memory up front and
cannot be overcommitted this way.

Page: `/fleet/advisor/` (signed in, scoped to the current workspace).
Code: `engine/advisor.py` (the method, pure numpy) and `fleet/advisor.py` (the
page, data loading, cache and the Economics panel).

## What it reads

| Host | Trace per VM |
|---|---|
| Digital twin | Simulated demand (`demand_mib`). Every number from a twin pool is simulated. |
| Agent host | Firecracker process RSS (`backed_mib`) when the agent reported it in at least half of the VM's samples, otherwise the guest's demand (`demand_mib`). On a containers host the agent's `backed_mib` is the cgroup's memory in use. |

The page offers three kinds of pool: all digital-twin hosts in the workspace
(the default), the Firecracker lab's static groups (agent hosts named
`fc-<letter>-static`, whose balloons never moved, so their RSS is what a host
backs without reclaim), and any single host. It reads at most the last 24 hours
per host and plans for the smallest usable memory in the pool, so the answer
holds for every host in it.

## Method

1. **Clean.** A VM with fewer than 30 readings, or readings in fewer than half
   of its intervals, is left out. Other gaps take the VM's previous reading
   (its first reading before it starts). Each trace is divided by its
   allocation, so it reads as the share of the allocation in use.
2. **Simulated hosts.** A host has N slots of the pool's mean allocation. Each
   slot follows one VM's history, drawn at random with replacement, with a
   chance proportional to that VM's allocation.
3. **Host risk event.** A 10-second interval in which the slots together use
   more than the host's usable memory.
4. **Two scenarios.** *Aligned*: every VM on its recorded clock, so bursts that
   happened together stay together (index 0 is the start of each host's
   history). *Shuffled*: each VM starts at a random point of its own history
   and wraps around, which assumes VMs are independent. Both draw the same VMs.
5. **Estimate.** For each N, 200 simulated hosts (50 to 200 on long histories,
   see Speed). P(event) is the mean share of intervals short across them. Its
   90% confidence band is the mean plus or minus 1.645 standard errors. The
   page also shows how the worst 5% of simulated hosts fare.
6. **Answer.** For each risk (1 in 100, 1 in 1,000, 1 in 10,000 intervals) the
   largest N whose upper confidence bound is at or below the risk, under each
   scenario. The recommendation is the smaller of the two. Draws are nested,
   so adding a slot can only add memory, and the search is a single scan.
7. **Report.** Overcommit ratio at this risk = N x mean allocation / usable memory. The page calls it "not confirmed" when the backtest below misses.
   Static (no overcommit) count = floor(usable memory / mean allocation). Gain =
   N minus the static count.
8. **Backtest.** Choose N on the first half of the history alone, then measure
   P(event) at that N on the second half, which the choice never saw (the worse
   of the two scenarios). The page shows target against realised: met (at or
   below target), near (up to 1.5 times it) or missed. Both halves use the same
   random host compositions, so the difference comes from time.

## How to read it

- **The band is not the whole uncertainty.** It covers the luck of the draw
  given the history. It does not cover the history being short or
  unrepresentative. The backtest is the check on that, which is why the page
  shows it next to the answer.
- **Short histories are weak.** A history of T intervals holds T moments in
  time. About 3 / r intervals are needed before a risk of r is more than an
  extrapolation: 50 minutes for 1 in 100, 8.3 hours for 1 in 1,000, 83 hours for
  1 in 10,000. Below that the page marks the answer weak. Below 1 hour of typical
  history it warns for every risk; below 10 minutes it gives no answer.
- **Aligned is strict for small pools.** A VM drawn twice moves in lockstep with
  itself, so with few VMs the aligned scenario sees more correlation than a real
  fleet would. That is deliberate: the recommendation takes the more
  conservative scenario.
- **Mean, not percentile.** Joint bursts are rare and concentrated: most
  simulated hosts never run short and a few run short often, so the 95th
  percentile host can sit below the mean. The answer bounds the mean.

## Economics panel

Arithmetic on the operator's inputs, not a measurement. Defaults and sources:

| Input | Default | Source |
|---|---|---|
| Host price | 4.389 USD per hour | AWS m7i.metal-48xl on a 1-year reservation, https://instances.vantage.sh/aws/ec2/m7i.metal-48xl |
| Memory per host | 768 GiB | Same instance |
| List price of memory | 0.0162 USD per GiB-hour | E2B and Daytona list price, https://fly.io/learn/ai-sandbox-pricing/ |

With R the overcommit ratio at the chosen risk and 1.0x as no overcommit:

- Fewer hosts for the same VMs: hosts saved per 100 = 100 x (1 - 1 / R), worth
  that share of the host price x 8,760 hours per host per year.
- More memory to sell on the same hosts: (R - 1) x GiB per host, worth that x
  the list price x 8,760 hours per host per year, if all of it sells.

For example, R = 1.10 gives about 9.1 hosts saved per 100 (about 350,000 USD a
year per 100 reserved hosts) or 76.8 GiB more per host (about 10,900 USD a
year per host at the list price). The panel assumes memory is what limits VMs
per host, and it applies the ratio found for the pool's own host size to hosts
of the size entered. On larger hosts the shuffled answer is usually higher and
the aligned one about the same.

## What it shows today

These come from the Console database on this machine on 2 December 2026 (not
committed), so they are examples, not results to cite.

- **Demo twin fleet, simulated** (3 hosts, 76 VMs, 90 minutes each, planned for
  78 GiB usable): 2.10x at 1 in 1,000 (55 VMs against 26 static), set by the
  aligned scenario. The backtest **missed** at every risk: a batch burst came
  in the second half, so a number chosen on the first 45 minutes would have run
  short in about 1.7% of intervals against a 0.1% target. The same three
  simulated fleets generated for 24 hours give 2.02x at 1 in 1,000 with the
  backtest met at all three risks.
- **Firecracker lab static groups, measured RSS** (Runs C, D and E, 12 VMs,
  about 13 VM-hours, planned for the 6 GiB usable the Console records for those
  hosts): 8 VMs against 6 static (1.25x) at every risk. Backtest met at 1 in
  100 and 1 in 1,000, missed at 1 in 10,000 (about 1 in 4,100 realised). This
  is RSS from short runs in a Linux VM on one Mac with nested virtualization;
  the aligned clock across three different runs is only each run's own start;
  and none of those hosts was overcommitted.

## Limits

- Not tested on a real overcommitted host. Every real run so far had memory to
  spare, so the advisor's number has never been checked against a host that
  actually ran short.
- The backtest checks stability over time on the same VMs. It does not test
  new VMs or a different mix.
- One host size. The answer for much larger hosts is usually higher under the
  shuffled scenario and about the same under the aligned one.
- No VM churn model: a slot keeps one VM's history for the whole window.
- Firecracker RSS without reclaim only rises during a VM's life, so a shuffled
  trace that wraps around starts again from boot.
- The risk event is the host running out, not a guest slowing down. Guest-level
  harm (time below a free-memory floor) is a separate measure.

## Speed

Measured on an Apple M4 Pro. The demo twin fleet (76 VMs x 540 intervals):
about 0.13 s for the method and about 0.75 s for the first page request
including loading the samples; later requests for the same tick come from the
cache in a few milliseconds. 24 hours of the same fleets (76 x 8,640): 1.6 s
with 200 simulated hosts, 0.4 s with 50, so the page uses
432,000 / intervals simulated hosts per count, between 50 and 200. Fewer
simulated hosts widen the band, which makes the answer stricter, not looser.
A fresh calculation is limited to 20 per user per minute.
