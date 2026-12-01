# MemoryOS

**Pack more microVMs per host, at a risk level you choose, proven on your own history before it goes live.**

MemoryOS is a memory control plane for Linux/KVM hosts running Firecracker
microVMs. Most VMs touch a fraction of the RAM they reserve. MemoryOS forecasts
each VM's working set, reclaims the rest through the balloon device, and holds a
stated miss rate (the **risk budget**) with online conformal calibration. Policy
changes are certified by replaying the host's own recorded telemetry in a digital
twin before they can be activated.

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
   0.5% to 10% and see memory reclaimed against latency cost before choosing one.

## Results in the digital twin

From `python manage.py evaluate_ai` on held-out seeds the forecaster never saw
(full write-up with every table, chart, and failure: [docs/evaluation/README.md](docs/evaluation/README.md)).

| Claim | Measured |
|---|---|
| The risk budget is what you get | Asking for 1%, 2%, 5% gave 1.00%, 2.00%, 5.02% realised miss rates on web fleets, 0.95%, 1.91%, 4.95% on drifting ones |
| Safe under the latency SLO | MemoryOS met the 5% p99 budget in 15 of 15 closed-loop runs with 0 OOM kills and a 0.25% squeeze rate; reactive balloon and PSI feedback each met it in 12 of 15 |
| More VMs per host where it matters | 64 GiB host of AI agent sandboxes: 57 VMs under the SLO, against 23 with static allocation, 30 with free page reporting, and 2 with the reactive balloon |
| Policy CI catches bad policies | The default policy passes certification; an aggressive one (10% risk, no headroom) fails on latency |
| Language features fail safe | Prompt injection reported and never applied, out-of-range values refused, 60 of 60 invented numbers caught |

Where it loses (also in the write-up): on calm web fleets a tuned reactive balloon
reclaims slightly more; bursty sandboxes still cause emergency deflates; a single
VM's 40-minute miss rate can reach 7.9% at a 2% budget; and the explanation check
does not catch a real number attached to the wrong strategy.

**How we know these are not just simulator artifacts:** see
[docs/validation/README.md](docs/validation/README.md), which separates what is
proven, what is simulated, what was measured on a real Linux kernel with real
programs, and what has not been tested yet.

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

See [docs/roadmap.md](docs/roadmap.md). All results come from the digital twin;
the host agent has been tested in simulate mode, not on a live Firecracker host.
