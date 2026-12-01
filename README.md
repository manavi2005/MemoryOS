# MemoryOS

**Pack more microVMs per host, at a risk level you choose, checked against your own history before it goes live.**

MemoryOS is a memory control plane for Linux/KVM hosts running Firecracker
microVMs. Firecracker backs only the guest pages a VM has touched, so operators
can already promise more memory than a host has. What they cannot see is how far
that is safe to go, or when tenants' bursts will coincide, and, unless free page
reporting is turned on, Firecracker on its own never hands back a page a guest
touched once and no longer uses. MemoryOS forecasts each VM's working set at a
stated miss rate (the **risk budget**, held with online conformal calibration),
uses those forecasts to set each VM's balloon limit and, in the digital twin, to
estimate how many VMs a host can hold at that risk (not yet tested on a real
overcommitted host), and uses the balloon device to return memory a guest touched
and no longer needs. Policy CI checks every policy change by replaying the host's
own recorded telemetry in a digital twin before it can be activated.

See [docs/product-scope.md](docs/product-scope.md) for the problem, users, and
features, and [docs/architecture.md](docs/architecture.md) for how it works.

## Main features

1. **Risk-budgeted reclaim with a live fleet console**: quantile forecasting plus
   adaptive conformal calibration sets each VM's balloon every 10 seconds.
2. **Policy CI**: plain-English policy compilation (validated, shown as a diff,
   confirmed by a human) and certification by replay before activation.
3. **Reproducible benchmarks** against static allocation, a reactive balloon,
   free page reporting, and PSI-driven feedback, with verified AI summaries and
   CSV/JSON exports.
4. **Risk dial**: on any host, replay its own recorded traffic at risk budgets from
   0.5% to 10% and see simulated memory reclaimed against latency cost before
   choosing one.

## Results in the digital twin

From `python manage.py evaluate_ai` on held-out seeds the forecaster never saw
(full write-up with every table, chart, and failure: [docs/evaluation/README.md](docs/evaluation/README.md)).

| Claim | Measured |
|---|---|
| The risk budget is what you get | Asking for 1%, 2%, 5% gave 1.00%, 2.00%, 5.02% realised miss rates on web fleets, 0.95%, 1.91%, 4.95% on drifting ones |
| Safe under the latency SLO | With the current controller defaults (a limit drops only after its target has stayed more than 64 MiB below it for 3 ticks, by at most 128 MiB per decision, and only while the guest keeps 192 MiB free, with memory given back at once below 128 MiB; the backed-memory cap does not act in these runs because the twin's lazy backing is off), MemoryOS met the 5% p99 budget in 15 of 15 closed-loop runs with 0 OOM kills, 1.04% p99 inflation and a 0.19% squeeze rate, reclaiming 38.19 GiB on average (43.88 before the free-memory floor and the smaller step); reactive balloon and PSI feedback each met it in 12 of 15 |
| More VMs per host where it matters | 64 GiB host of AI agent sandboxes: 57 VMs under the SLO if balloon limits become host memory, against 23 with static allocation and no overcommit, 25 to 29 with static allocation on a lazily-backed host such as Firecracker (a one-off check in the same twin, quoted in the evaluation's density caveat but not yet computed by `evaluate_ai`, so a fair gain of about 2.0x to 2.3x), 30 with free page reporting, and 2 with the reactive balloon. Simulated only: not yet reproduced on real hardware. The real Firecracker runs (below) measured host memory for small groups of microVMs, not density, and much of the saving they found came from slowing the guests |
| Policy CI checks every policy before it goes live | The default policy (2% risk, 10% headroom) passes every required gate on a replayed sandbox host (p99 +1.78%). The test that expected an aggressive policy (10% risk, no headroom) to fail now sees it pass: the gentler controller defaults kept its replayed p99 at +3.19%, under the 5% budget (it was +5.70% and failed before the hysteresis, the floor and the smaller step), so 9 of 10 realistic tests behaved as expected. The test was not retuned |
| Language features fail safe | Prompt injection reported and never applied, out-of-range values refused, 60 of 60 invented numbers caught |

Where it loses (also in the write-up): on calm web fleets a tuned reactive balloon
reclaims slightly more; bursty sandboxes still cause emergency deflates; a single
VM's 40-minute miss rate can reach 7.9% at a 2% budget; certification no longer
rejects the aggressive policy its test expected it to reject; and the explanation
check does not catch a real number attached to the wrong strategy.

## Results on real systems

**Results on real Firecracker (1 December 2026).** The real agent and Console drove
Firecracker 1.18 microVMs in a Lima Linux VM with nested virtualization on an Apple
M4 Pro Mac, and every run was judged by a rule written before it. Runs A and B (4
microVMs, 15 minutes static, then 15 minutes under a policy certified by Policy CI)
failed: mean host memory (summed Firecracker RSS) was 2.9% higher under MemoryOS,
because much of what the balloons held had never been backed and the controller
reversed direction so often that about 2.7 GiB was handed back and faulted in again.
After the controller was changed, Run C put 4 static and 4 MemoryOS microVMs side by
side for 60 minutes live. On its own it was invalid: before MemoryOS did anything,
the MemoryOS group used 0.668 times the static group's host memory. Run D swapped the
groups between the microVM slots and was invalid alone for the mirror reason (1.284),
which showed that the slots, not the groups, set guest speed. Combined as the rule
written before Run D says, the MemoryOS groups used 24.9% less host memory with no
guest OOM kill or killed workload step, a success under that rule. But the managed
guests did much less work (about 29% of the static guests' workload steps, stalled
for minutes after their balloons moved), two of them were squeezed to 3 and 0 MiB
available, and at equal work the saving is an estimated 7 to 19%. Run E then tested a
guest free-memory floor and a squeeze guard read from each guest's MemAvailable, on
8 microVMs in interleaved pairs with 30 minutes live. It was INVALID under the rule
written before it: before go-live, with every balloon at 0, the MemoryOS group
already used 0.79 times the static group's host memory (the rule needs 0.90 to 1.10),
so the groups were not matched. Its Phase 2 numbers are not a result: 31.2% less host
memory, but the managed guests made only 0.34 times the static guests' schedule
progress (and 0.47 before any balloon moved). Safety did improve: no managed guest
fell below 122 MiB available (3 and 0 MiB in Runs C and D), no guest had extra major
page faults in Phase 2, and no guest had an OOM kill or a killed step. Full write-up:
[docs/validation/firecracker-results.md](docs/validation/firecracker-results.md#runs-c-and-d-combined)
and [Run E](docs/validation/firecracker-results.md#run-e-results).

**Real programs on a real Linux kernel (cgroup lab).** On five working-set traces
recorded from real programs, the calibrated bounds stayed within the 2%, 5% and 10%
risk budgets on every trace, with a forecaster trained only on simulated data. In
the closed loop, forecast misses pooled 2.28% at a 2% budget over three seeds, and
MemoryOS caused 3.5x to 13x less kernel memory-stall time than a reactive balloon.
It also slowed some programs (ETL jobs about 5x at p95 at two of three seeds, a
page-cache-heavy reader 4x to 5x).

[docs/validation/README.md](docs/validation/README.md) separates what is proven,
what is simulated, what was measured on real systems, and what has not been tested
yet.

## Quick start

Requires Python 3.11 and Graphviz (only for regenerating the ER diagram).

```bash
git clone git@github.com:manavi2005/MemoryOS.git
cd MemoryOS
python3.11 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env            # optional: add ANTHROPIC_API_KEY for the language features
python manage.py migrate
python manage.py train_forecaster   # about 15 seconds; writes var/models/forecaster.joblib
python manage.py runserver
```

Open http://127.0.0.1:8000, create an account, and start a demo fleet.

### Environment variables

| Variable | Needed | Purpose |
|---|---|---|
| `DJANGO_SETTINGS_MODULE` | no | `config.settings.development` (default) or `config.settings.production` |
| `DJANGO_SECRET_KEY` | production | Django secret key |
| `DJANGO_ALLOWED_HOSTS` | production | Comma-separated host names |
| `ANTHROPIC_API_KEY` | no | Enables Claude for policy compilation and explanations. Without it the app uses its rule parser and template explanations. |
| `MEMORYOS_LLM_MODEL` | no | Defaults to `claude-opus-5-5` |
| `GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET` | no | Shows "Continue with Google" |

### Tests

```bash
python manage.py test                                     # Django apps and the engine
python -m unittest discover -s agent/tests -t .           # host agent
```

## Repository layout

| Path | What it does |
|---|---|
| `engine/` | Pure Python controller and digital twin: workloads, simulator, baselines, forecaster, conformal calibration, MemoryOS strategy, metrics, certification replay |
| `intelligence/` | Forecaster service, Claude client, plain-English policy compiler, verified explainer, evaluation |
| `fleet/` | Hosts, microVMs, telemetry, controller decisions, alerts, agent ingest API |
| `policies/` | Policies, certification, activation |
| `benchmarks/` | Strategy benchmarks, charts, exports |
| `accounts/` | Sign in, workspaces, roles |
| `agent/` | Standalone Linux host agent for Firecracker |
| `docs/` | Architecture, data model and ER diagram, security, evaluation, deployment |

## Status

See [docs/roadmap.md](docs/roadmap.md). Most results come from the digital twin.
The host agent has also run live against real Firecracker microVMs. In Runs A and B
it worked end to end with no OOM kills but saved no host memory on average. The
controller changes that result called for are implemented: MemoryOS never lowers a
limit, in one decision, by more than the memory the host has backed and the guest
is not using (from each VM's Firecracker RSS), with hysteresis that is slow to take
memory and quick to give it back, and it resets a VM's history when its guest
reboots. Runs C and D tested them. On real Firecracker, MemoryOS cut host memory by
about 25% under the rule written before Run D, but on this nested-virtualization
host much of that came from slowing the managed guests to about 30% of the static
guests' work and squeezing two of them to the edge; at equal work the saving is an
estimated 7 to 19%, and the squeeze guard of that time could not fire on real
Firecracker
([docs/validation/firecracker-results.md](docs/validation/firecracker-results.md#runs-c-and-d-combined)).
The squeeze guard now reads each guest's MemAvailable, and a guest free-memory floor
gives memory back at once below 128 MiB available. Run E tested both: no managed
guest fell below 122 MiB available and none had extra major page faults. But Run E
was INVALID under the rule written before it, because the groups were not matched
before go-live, so it cannot say whether MemoryOS saves memory at equal work (its
31.2% lower host memory came with 0.34 times the static guests' work and is not a
result). Next: find out why identical microVMs run at different speeds on this host,
or rerun on a host without nested virtualization
([Run E](docs/validation/firecracker-results.md#run-e-results)).
