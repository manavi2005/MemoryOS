# Development progress and roadmap

Status as of December 1, 2026. Responsible member for every task: Manavi Chaudhry.

| Task | Current status | Responsible member | Expected completion |
|---|---|---|---|
| Django core features | Done: 5 apps, 14 models, workspace roles, sign in and sign up, fleet console, host and VM pages, policy CRUD, benchmark runner, alerts, admin. In progress: polish and screenshots. | Manavi Chaudhry | Dec 3 |
| Database and APIs | Done: migrations, constraints, agent ingest API with hashed keys, chart JSON endpoints, one rate-limited public endpoint, CSV and JSON exports. Remaining: retention policy for telemetry. | Manavi Chaudhry | Dec 3 |
| AI integration | Done: quantile forecaster with adaptive conformal calibration driving the controller, plain-English policy compiler (rules first, Claude when needed), verified explanations with fallbacks. Remaining: live Claude evaluation with an API key. | Manavi Chaudhry | Dec 5 |
| Evaluation and testing | Done: 350+ automated tests, held-out forecaster evaluation, digital-twin fidelity fixes (deflate-on-OOM, guest page cache), benchmark suite across scenarios and seeds, density search, ten realistic test cases (9 of 10 behave as expected with the current controller defaults: the aggressive policy that certification used to reject now passes, with replayed p99 +4.72% under the 5% budget), failure analysis, before and after improvement (`docs/evaluation/`), real-kernel cgroup lab (`docs/validation/`). Remaining: the rows below. | Manavi Chaudhry | Dec 6 |
| Real Firecracker lab, Runs A and B | Done Dec 1: 4 Firecracker microVMs in a Lima Linux VM on an M4 Pro Mac, 15 minutes static (Run A), then 15 minutes with the agent live under a certified policy (Run B: 2% risk budget, 10% headroom). Zero guest OOM kills and zero killed workload steps, but mean host memory (summed Firecracker RSS) was 2.9% higher than static: a failure under the 15% target set before the runs. Write-up: `docs/validation/firecracker-results.md`. | Manavi Chaudhry | Done |
| Controller changes from Runs A and B | Done in code: never lower a limit in one decision by more than the memory the host has backed and the guest is not using, from each VM's Firecracker RSS; a limit drops only after the forecast has stayed more than 64 MiB below it for 3 ticks (30 seconds), and then only to the highest forecast seen in that time; rises apply at once; a VM's history and controller state reset when its guest reboots. Each was tested in the twin first, then on real Firecracker in Runs C and D (below). Remaining: the squeeze guard and spare-memory rows below. | Manavi Chaudhry | Done (code) |
| Host agent | Done: telemetry, balloon targets, live run against real Firecracker, Firecracker RSS (`backed_mib`) and an instance id reported per VM, every balloon it moved deflated when it stops (SIGINT, SIGTERM, and SIGHUP unless started under `nohup`), and a non-zero exit if that deflate fails. The deflate on exit is unit-tested against fake Firecracker sockets and ran on real Firecracker at the end of Runs C and D: the agent set all four balloon targets to 0 and Firecracker accepted each call. Remaining: record the guests giving that memory back (the recorder had already stopped in Runs C and D). | Manavi Chaudhry | Not dated yet |
| Digital twin baselines | In progress: lazy backing is available as an option (`HostConfig.lazy_backing`), and runs with it report mean and peak backed memory (`engine/README.md`). Remaining: the lazy-static baseline in the published evaluation, so density gains are measured against a fair static. | Manavi Chaudhry | Not dated yet |
| Real Firecracker reruns, Runs C and D | Done Dec 1: 8 microVMs side by side in the same Linux VM, 4 static and 4 managed, each group on a fresh Console host, 60 minutes live; Run D swapped the groups between the microVM slots. Each run was invalid on its own (Phase 1 ratios 0.668 and 1.284: the slots, not the groups, set guest speed). Combined as the rule written before Run D says: 24.9% less host memory for the MemoryOS groups, no guest OOM kill or killed step, a success under that rule. But the managed guests finished about 29% of the static guests' workload steps, two were squeezed to 3 and 0 MiB available, and at equal work the saving is an estimated 7 to 19%. Write-up: `docs/validation/firecracker-results.md` ("Runs C and D combined"). | Manavi Chaudhry | Done |
| Fix the squeeze guard | Not started. The Console's squeeze check (demand > limit + 1 MiB) cannot fire on real Firecracker, because a guest's MemTotal is about 41 MiB below its allocation, so the back-off after a squeeze never triggered in Runs C and D. Plan: judge a squeeze from the guest's MemAvailable, which the agent already reports; test in the twin first. | Manavi Chaudhry | Not dated yet |
| Do not squeeze when the host has spare memory | Not started. In Runs C and D the Linux VM never had less than 7,810 MiB (about 7.6 GiB) free, yet two managed guests were squeezed to 3 and 0 MiB available. Plan: take memory from a guest only when the host is short of it. | Manavi Chaudhry | Not dated yet |
| Throughput as a co-primary measure | Not started. Add workload steps finished and MiB filled per group to `analyze_paired_run.py` and to the rule, written before the next run, so a saving that comes from slowing the guests cannot count as a success. | Manavi Chaudhry | Not dated yet |
| Rerun on a host without nested virtualization | Not started; needs hardware. Repeat the paired comparison on bare-metal KVM (or a non-nested host), where faulting memory back in should be much faster than the 0.2 to 0.8 MiB per second measured in these nested guests. | Manavi Chaudhry | Not dated yet |
| Deployment | Done: production settings, health check, CI, deployment guide, cost and scaling analysis. Remaining: deploy to PythonAnywhere. | Manavi Chaudhry | Dec 6 |
| Documentation | Done: README, AI documentation, architecture, data model with ER diagram, security, product scope, evaluation write-up, validation pages, deployment guide, demo video script. Remaining: record the demo video. | Manavi Chaudhry | Dec 7 |

## Next milestones in order

1. Fix the squeeze guard (judge a squeeze from the guest's MemAvailable reported by
   the agent) and stop squeezing guests when the host has memory to spare; test both
   in the twin first.
2. Add throughput (steps finished, MiB filled) as a co-primary measure in the
   analysis and the rule, written before the next run.
3. Rerun the paired comparison, both ways round, on a non-nested host or with
   bare-metal KVM.
4. Add the lazy-static baseline to the published evaluation (the twin's lazy backing
   option is in place) and publish density against it.
5. Evaluate the language features live: compiler field accuracy on a labelled set,
   and the share of explanations whose numbers verify.
6. Deploy, record the demo, and talk to two or three microVM operators about the
   risk-budget interface.
