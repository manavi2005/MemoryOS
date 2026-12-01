# Development progress and roadmap

Status as of December 1, 2026. Responsible member for every task: Manavi Chaudhry.

| Task | Current status | Responsible member | Expected completion |
|---|---|---|---|
| Django core features | Done: 5 apps, 14 models, workspace roles, sign in and sign up, fleet console, host and VM pages, policy CRUD, benchmark runner, alerts, admin. In progress: polish and screenshots. | Manavi Chaudhry | Dec 3 |
| Database and APIs | Done: migrations, constraints, agent ingest API with hashed keys, chart JSON endpoints, one rate-limited public endpoint, CSV and JSON exports. Remaining: retention policy for telemetry. | Manavi Chaudhry | Dec 3 |
| AI integration | Done: quantile forecaster with adaptive conformal calibration driving the controller, plain-English policy compiler (rules first, Claude when needed), verified explanations with fallbacks. Remaining: live Claude evaluation with an API key. | Manavi Chaudhry | Dec 5 |
| Evaluation and testing | Done: 350+ automated tests, held-out forecaster evaluation, digital-twin fidelity fixes (deflate-on-OOM, guest page cache), benchmark suite across scenarios and seeds, density search, ten realistic test cases (9 of 10 behave as expected with the current controller defaults: the aggressive policy that certification used to reject now passes, with replayed p99 +4.72% under the 5% budget), failure analysis, before and after improvement (`docs/evaluation/`), real-kernel cgroup lab (`docs/validation/`). Remaining: the rows below. | Manavi Chaudhry | Dec 6 |
| Real Firecracker lab, Runs A and B | Done Dec 1: 4 Firecracker microVMs in a Lima Linux VM on an M4 Pro Mac, 15 minutes static (Run A), then 15 minutes with the agent live under a certified policy (Run B: 2% risk budget, 10% headroom). Zero guest OOM kills and zero killed workload steps, but mean host memory (summed Firecracker RSS) was 2.9% higher than static: a failure under the 15% target set before the runs. Write-up: `docs/validation/firecracker-results.md`. | Manavi Chaudhry | Done |
| Controller changes from Runs A and B | Done in code: never lower a limit in one decision by more than the memory the host has backed and the guest is not using, from each VM's Firecracker RSS; a limit drops only after the forecast has stayed more than 64 MiB below it for 3 ticks (30 seconds), and then only to the highest forecast seen in that time; rises apply at once; a VM's history and controller state reset when its guest reboots. Each was tested in the twin first. Remaining: the first real test, Run C (below). | Manavi Chaudhry | Done (code) |
| Host agent | Done: telemetry, balloon targets, live run against real Firecracker, Firecracker RSS (`backed_mib`) and an instance id reported per VM, every balloon it moved deflated when it stops (SIGINT, SIGTERM, and SIGHUP unless started under `nohup`), and a non-zero exit if that deflate fails. The deflate on exit is unit-tested against fake Firecracker sockets. Remaining: check the deflate on exit against real Firecracker. | Manavi Chaudhry | Not dated yet |
| Digital twin baselines | In progress: lazy backing is available as an option (`HostConfig.lazy_backing`), and runs with it report mean and peak backed memory (`engine/README.md`). Remaining: the lazy-static baseline in the published evaluation, so density gains are measured against a fair static. | Manavi Chaudhry | Not dated yet |
| Real Firecracker rerun (Run C) | In progress since Dec 1: 8 microVMs side by side in the same Linux VM, 4 static and 4 managed, the managed group on a fresh Console host with no stored history, workload steps anchored to fixed times after the workload starts, 60 minutes live. Protocol written before the run: `docs/validation/firecracker-results.md`. Result pending. | Manavi Chaudhry | Result pending |
| Deployment | Done: production settings, health check, CI, deployment guide, cost and scaling analysis. Remaining: deploy to PythonAnywhere. | Manavi Chaudhry | Dec 6 |
| Documentation | Done: README, AI documentation, architecture, data model with ER diagram, security, product scope, evaluation write-up, validation pages, deployment guide, demo video script. Remaining: record the demo video. | Manavi Chaudhry | Dec 7 |

## Next milestones in order

1. Finish Run C and report its result against the rule written before it, whatever
   it shows. If time allows, repeat it with the groups swapped to check for slot
   effects.
2. Add the lazy-static baseline to the published evaluation (the twin's lazy backing
   option is in place) and publish density against it.
3. Evaluate the language features live: compiler field accuracy on a labelled set,
   and the share of explanations whose numbers verify.
4. Deploy, record the demo, and talk to two or three microVM operators about the
   risk-budget interface.
