# Infrastructure, cost, and scaling

Measured numbers come from this repository on a laptop CPU (Apple silicon, Python
3.11). Estimates are labelled as estimates.

## What the app needs today

| Resource | Need | Basis |
|---|---|---|
| CPU | 1 core is plenty for a demo or a small team | The forecaster predicts 80 VMs in **0.68 ms** (500 VMs in 4.1 ms) per 10-second control tick, measured. A full 5-strategy benchmark of 32 VMs over 4 simulated hours runs in **about 0.9 s**, measured. |
| GPU | None | Trees on CPU are fast enough; a GPU would add cost and no value. |
| RAM | About 300 MB per web worker | Django plus numpy and scikit-learn; the model file is 285 KiB. |
| Storage | About 60 KB per VM per simulated hour | One telemetry row per VM per tick (360 per hour). The demo fleet (76 VMs, 90 minutes) is about 10 MB of SQLite. |
| Database | SQLite for the demo | Fine for one host's web worker. Real agents posting every 10 seconds need PostgreSQL (below). |
| AI inference | Local forecaster in-process; Claude API on demand | Language calls happen only when an operator clicks Compile or Explain. |

## Cost of the language features

Prices are Anthropic's published API rates per million tokens: Claude Opus 5.5
(the default) $4 input and $20 output, Claude Sonnet 5.5 $2 and $10, Claude Haiku
5.5 $0.10 and $0.50. Token counts are **estimates** from prompt sizes (about 3,500
characters for a compile request, 2,700 for an explanation, at roughly 4 characters
per token) plus an allowance for adaptive thinking at low effort. Live counts are
logged per request in `AIInteraction` once an API key is configured.

| Request | Input tokens (est.) | Output + thinking tokens (est.) | Opus 5.5 | Haiku 5.5 |
|---|---|---|---|---|
| Compile a policy sentence (model route) | 900 | 800 | $0.020 | $0.0005 |
| Explain a benchmark or certification | 700 | 600 | $0.015 | $0.0004 |

The rule parser answers most compile requests for free (no model call), and
explanations are cached by the hash of their facts, so repeat views cost nothing.

## Self-hosted versus hosted AI

| Factor | Self-hosted open model (8B class on a GPU) | Hosted Claude API |
|---|---|---|
| Hardware | One GPU instance (for example a 24 GB card), about $0.70 to $1.20 per hour | None |
| Estimated monthly cost | About $500 to $870 running all month, idle most of the time | Pay per request: at 100 language requests a day (about 3,000 a month at $0.0175 each), about $53 a month on Opus 5.5 or about $1.40 on Haiku 5.5 (estimates above) |
| Latency | Low once warm; cold starts if scaled to zero | A few seconds per request, bounded by a 25 s timeout and a circuit breaker |
| Maintenance | Model serving, updates, GPU drivers, security patches | None beyond key rotation |
| Scalability | Add GPUs as request volume grows | Rate limits scale with the account tier |
| Privacy | Operator text stays in-house | Policy sentences and benchmark facts (no tenant data, no VM contents) go to Anthropic |
| Quality on these tasks | Weaker at structured extraction with tricky phrasing and at faithful summaries | Strong; still verified and validated server side |

**Decision: hosted API.** Language requests are rare and human-triggered, so a GPU
would sit idle almost all the time. The hot path (forecasting) is already
self-hosted, on CPU, which is where the privacy-sensitive telemetry lives.

## Scaling to 10,000 daily active users

Assumptions: 10,000 operators sign in daily; their workspaces manage 2,000 real
hosts with 50 VMs each (100,000 VMs); each operator makes 3 language requests a
day; dashboards refresh every 30 seconds while open (20 minutes a day per user).

| Question | Answer |
|---|---|
| Infrastructure | 4 to 8 web workers behind a load balancer; a separate ingest service; PostgreSQL with a time-series extension (TimescaleDB) or partitioned tables; Redis for the shared cache, rate limits, and circuit breaker; a task queue (Celery or RQ) for benchmarks and certifications. |
| Primary bottleneck | **Telemetry writes.** 100,000 VMs reporting every 10 seconds is 10,000 rows per second, which SQLite cannot take. Batch inserts per host (one write per agent post), keep raw samples for 7 days, and roll older data up to 1-minute averages. |
| Forecasting load | A 50-VM host takes about 0.45 ms per tick (between the measured 0.15 ms for 10 VMs and 0.68 ms for 80). 2,000 hosts need about 0.9 CPU-seconds per 10-second tick, roughly a tenth of one core in total. Run it inside the ingest service or on the hosts themselves. |
| AI inference cost | 30,000 language requests a day. With the rule parser answering about half of compile requests and cached explanations, model calls are roughly 15,000 a day: about $260 a day on Opus 5.5 or about $7 a day on Haiku 5.5 (estimates). Routing simple explanations to Haiku is the first lever. |
| Keeping performance | Move benchmarks and certification off the request path into the queue; paginate and downsample chart endpoints (already capped at 4,320 points); serve static files from a CDN; cache dashboard aggregates for 10 seconds. |
| Architecture changes | Split the agent ingest API into its own service; shard telemetry by workspace; a per-workspace queue so one tenant's certification cannot delay another's; stream chart updates over server-sent events instead of polling. |

## Security and reliability at scale

See [security.md](security.md). The controls that change at scale: rate limits
and the circuit breaker move to Redis so they are global, agent keys get a
rotation schedule, and `/healthz/` feeds an uptime monitor with alerts.
