# Data model

![ER diagram](er_diagram.png)

The diagram is generated from the live models by
`python docs/data_model/generate_er_diagram.py`, so it always matches the code
(PDF: [er_diagram.pdf](er_diagram.pdf)).

Fourteen models in five apps. Each app owns one product feature.

Every constraint and delete rule below is exercised by
`python docs/data_model/validate_constraints.py`, which tries to break each one
on a throwaway database and writes
[constraint_validation.md](constraint_validation.md) (26 of 26 behave as designed).

## Tenancy: `accounts`

| Model | What it represents | Why it exists |
|---|---|---|
| **Workspace** | A team's fleet | Every host, policy, and benchmark belongs to one. All queries are scoped to it, which is how one operator's data stays invisible to another. |
| **Membership** | A user's role in a workspace (owner, operator, viewer) | Permission checks: owners and operators change things, viewers only read. Unique on (user, workspace). |

`Workspace.owner` uses **PROTECT**: deleting a user account must not silently
delete a team's fleet. `Membership` rows **CASCADE** with either side because a
role means nothing without both.

## Fleet and telemetry: `fleet`

| Model | What it represents | Why it exists |
|---|---|---|
| **Host** | A Linux/KVM server, either a digital twin or a real host with an agent | The unit of capacity, of certification, and of policy scope. Stores the controller's resumable state as JSON. |
| **MicroVM** | One Firecracker VM: allocation, floor, current limit, last reported tick | The thing being reclaimed from. `current_limit_mib` is allocation minus balloon. `last_seen_tick` (agent hosts only) lets VMs that stopped reporting drop out of totals and replays. |
| **AgentKey** | A credential for a host agent | Only a SHA-256 hash is stored; the raw key is shown once. |
| **HostSample** | Host telemetry for one 10-second tick | Fleet and host charts, pressure history. |
| **VMSample** | VM telemetry for one tick: demand, limit, forecast bound, squeeze, latency | The recorded history that certification replays. |
| **ControllerDecision** | One reclaim, return, or back-off with the signal that caused it | Explainability and audit. |
| **Alert** | A safety event: squeeze, OOM, pressure, stale agent, policy change | Operator attention. |

Constraints worth noting:

- `Host`: unique (workspace, name); `reserved_memory_mib < total_memory_mib` (CheckConstraint).
- `MicroVM`: unique (host, vm_id); `min_mib <= allocated_mib`; `current_limit_mib <= allocated_mib`. `clean()` gives friendly form errors for the same rules.
- `HostSample` and `VMSample`: unique (host or VM, tick), so a retried ingest cannot double-count a tick. Indexed on (parent, -tick) because every chart reads the most recent window.

Delete behaviour: telemetry, keys, and decisions **CASCADE** with their host or
VM (they have no meaning without it). `Alert.vm` and `ControllerDecision.policy`
use **SET_NULL** so the audit trail survives deleting a VM or a policy.

## Policies and policy CI: `policies`

| Model | What it represents | Why it exists |
|---|---|---|
| **Policy** | A risk budget plus safety settings, optionally scoped to one host | Operators state intent ("2% risk, 10% headroom"), not raw controller knobs. Status moves draft -> certified or rejected -> active -> retired. |
| **Certification** | The result of replaying a host's recorded history and stress scenarios under a policy | The gate: a policy cannot be activated on a host without a passing certification newer than its last edit. |

`Policy` has CheckConstraints mirroring its validators (risk budget 0.1% to 20%,
headroom 0 to 50%, step 64 to 8192 MiB, latency budget 0.5% to 50%, floor at least
128 MiB) so the database rejects bad values even if a form is bypassed, and is
unique on (workspace, name). `Policy.host` uses **SET_NULL** so a policy outlives
a decommissioned host as history. `Certification` **CASCADE**s with its policy and
host.

## Benchmarks: `benchmarks`

| Model | What it represents | Why it exists |
|---|---|---|
| **BenchmarkRun** | One seeded scenario replayed under every strategy | Reproducible evidence. Same seed, same workload, only the policy differs. |
| **BenchmarkResult** | One strategy's outcome in a run | Unique on (run, strategy). Holds the downsampled series for charts. |

`BenchmarkRun` CheckConstraints bound the VM count (4 to 80), duration (60 to 2160
ticks), and risk budget so a request cannot ask for a simulation too large to run
inside a web request.

## AI audit: `intelligence`

| Model | What it represents | Why it exists |
|---|---|---|
| **AIInteraction** | Every language-feature request: route (rules, model, template, fallback, cache), model, tokens, latency, verification result | Cost accounting, debugging, the explanation cache, and evidence for the evaluation. |

It uses **SET_NULL** for both workspace and user so cost history survives
account deletion.
