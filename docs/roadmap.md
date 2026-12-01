# Development progress and roadmap

Status as of December 1, 2026. Responsible member for every task: Manavi Chaudhry.

| Task | Current status | Responsible member | Expected completion |
|---|---|---|---|
| Django core features | Done: 5 apps, 14 models, workspace roles, sign in and sign up, fleet console, host and VM pages, policy CRUD, benchmark runner, alerts, admin. In progress: polish and screenshots. | Manavi Chaudhry | Dec 3 |
| Database and APIs | Done: migrations, constraints, agent ingest API with hashed keys, chart JSON endpoints, one rate-limited public endpoint, CSV and JSON exports. Remaining: retention policy for telemetry. | Manavi Chaudhry | Dec 3 |
| AI integration | Done: quantile forecaster with adaptive conformal calibration driving the controller, plain-English policy compiler (rules first, Claude when needed), verified explanations with fallbacks. Remaining: live Claude evaluation with an API key. | Manavi Chaudhry | Dec 5 |
| Evaluation and testing | Done: 350+ automated tests, held-out forecaster evaluation, digital-twin fidelity fixes (deflate-on-OOM, guest page cache), benchmark suite across scenarios and seeds, density search, ten realistic test cases, failure analysis, before and after improvement (`docs/evaluation/`), real-kernel cgroup lab (`docs/validation/`). Remaining: the rows below. | Manavi Chaudhry | Dec 6 |
| Real Firecracker lab, first run | Done Dec 1: 4 Firecracker microVMs in a Lima Linux VM on an M4 Pro Mac, 15 minutes static, then 15 minutes with the agent live under a certified policy (2% risk budget, 10% headroom). Zero guest OOM kills and zero killed workload steps, but mean host memory (summed Firecracker RSS) was 2.9% higher than static: a failure under the 15% target set before the runs. Write-up: `docs/validation/firecracker-results.md`. | Manavi Chaudhry | Done |
| Controller changes from the Firecracker run | Not started: cap balloon growth at memory the host has actually backed (Firecracker RSS), add a dwell time or hysteresis so a balloon stops reversing direction every tick, reset a VM's history when its guest reboots. Each is tested in the twin first. | Manavi Chaudhry | Not dated yet |
| Host agent | Done: telemetry, balloon targets, live run against real Firecracker, deflating every balloon it moved when it stops (unit-tested against fake Firecracker sockets, not yet run against real Firecracker). Remaining: report each VM's Firecracker RSS (needed for the cap above and for a real "host memory backing VMs" figure in the Console). | Manavi Chaudhry | Not dated yet |
| Digital twin baselines | Not started: a lazy-static baseline (static charged only for memory its VMs have touched) and a host cost based on touched memory, so density gains are measured against a fair static. | Manavi Chaudhry | Not dated yet |
| Real Firecracker rerun | Not started: 4 static and 4 managed microVMs at the same time, workload steps anchored to fixed times after the workload starts (written in `guest_workload.sh`; the guest image needs rebuilding), 60 minutes or more, the managed group on a fresh Console host with no stored history. Protocol fixed in writing before it starts. | Manavi Chaudhry | Not dated yet |
| Deployment | Done: production settings, health check, CI, deployment guide, cost and scaling analysis. Remaining: deploy to PythonAnywhere. | Manavi Chaudhry | Dec 6 |
| Documentation | Done: README, AI documentation, architecture, data model with ER diagram, security, product scope, evaluation write-up, validation pages, deployment guide, demo video script. Remaining: record the demo video. | Manavi Chaudhry | Dec 7 |

## Next milestones in order

1. Controller changes from the Firecracker run, with the agent reporting Firecracker
   RSS, each tested first in the digital twin.
2. Add the lazy-static baseline and a touched-memory host cost to the twin, and
   publish density against it.
3. Rerun real Firecracker with 4 static and 4 managed microVMs side by side for 60
   minutes or more, under a protocol written before the run.
4. Evaluate the language features live: compiler field accuracy on a labelled set,
   and the share of explanations whose numbers verify.
5. Deploy, record the demo, and talk to two or three microVM operators about the
   risk-budget interface.
