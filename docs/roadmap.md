# Development progress and roadmap

Status as of November 30, 2026. Responsible member for every task: Manavi Chaudhry.

| Task | Current status | Responsible member | Expected completion |
|---|---|---|---|
| Django core features | Done: 5 apps, 14 models, workspace roles, sign in and sign up, fleet console, host and VM pages, policy CRUD, benchmark runner, alerts, admin. In progress: polish and screenshots. | Manavi Chaudhry | Dec 3 |
| Database and APIs | Done: migrations, constraints, agent ingest API with hashed keys, chart JSON endpoints, one rate-limited public endpoint, CSV and JSON exports. Remaining: retention policy for telemetry. | Manavi Chaudhry | Dec 3 |
| AI integration | Done: quantile forecaster with adaptive conformal calibration driving the controller, plain-English policy compiler (rules first, Claude when needed), verified explanations with fallbacks. Remaining: live Claude evaluation with an API key. | Manavi Chaudhry | Dec 5 |
| Evaluation and testing | Done: 350+ automated tests, held-out forecaster evaluation. Remaining: digital-twin fidelity fixes (deflate-on-OOM, guest page cache), benchmark suite across scenarios and seeds, density search, five realistic test cases, failure analysis, before and after improvement. | Manavi Chaudhry | Dec 6 |
| Deployment | Done: production settings, health check, CI. Remaining: deploy to PythonAnywhere, deployment guide, cost and scaling analysis. | Manavi Chaudhry | Dec 6 |
| Documentation | Done: README, AI documentation, architecture, data model with ER diagram, security, product scope. Remaining: evaluation write-up, deployment guide, demo video script. | Manavi Chaudhry | Dec 7 |

## Next milestones in order

1. Make the digital twin more faithful: model Firecracker's `deflate_on_oom` (a squeezed
   guest pulls memory back from the balloon instead of being killed) and guest page
   cache (which free page reporting cannot reclaim but a balloon can).
2. Run the full benchmark and density evaluation on held-out seeds and publish the
   numbers, including where MemoryOS loses.
3. Evaluate the language features live: compiler field accuracy on a labelled set,
   and the share of explanations whose numbers verify.
4. Deploy, record the demo, and talk to two or three microVM operators about the
   risk-budget interface.
