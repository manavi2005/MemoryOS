# Security and reliability

The safeguards below match the actual risks of a system that changes how much
memory other people's workloads get.

| Risk | Safeguard | Where |
|---|---|---|
| Secrets in the repository | All secrets come from environment variables (`.env` locally, host config in production). `.env` is gitignored; `.env.example` lists names only. Production refuses to start without `DJANGO_SECRET_KEY` and `DJANGO_ALLOWED_HOSTS`. | `config/settings/` |
| Secrets in output | `/healthz/` reports only "ok", "missing", "configured" style states. AI errors are logged without prompts or headers. | `config/health.py`, `intelligence/llm.py` |
| Unauthenticated access | Every page requires sign-in (custom middleware) except sign-in, sign-up, OAuth, admin, health, and API paths, which authenticate themselves. Logout is POST only. | `accounts/middleware.py` |
| API callers getting HTML redirects | JSON endpoints answer `401` JSON. | `common/api_auth.py` |
| Cross-tenant data access | Every query is filtered by the requester's workspace; another workspace's object is a 404. | `accounts/workspace.py` and every view |
| Privilege misuse | Viewers cannot change anything (403). Only owners add members. | `require_editor` |
| Stolen agent credentials | Agent keys are random 256-bit tokens, stored only as SHA-256 hashes, compared in constant time, revocable, shown once. | `fleet/models.py` |
| Abuse and runaway cost | Rate limits on AI endpoints (per user, per minute and per day), on agent ingest (per key), and on the public API (per IP). Simulation size is bounded by model constraints so a request cannot launch an unbounded job. | `common/ratelimit.py`, model CheckConstraints |
| Prompt injection through policy text | Operator text is wrapped as untrusted data, the model can only fill a strict JSON schema, every value is re-validated server side, requests that are not policy settings are listed and ignored, and nothing is saved without a human confirming a diff. The model has no tools and cannot act. | `intelligence/policy_compiler.py` |
| Invented numbers in AI explanations | Every number in a model-written explanation is checked against the source data; if any number cannot be matched, the user sees a deterministic template explanation instead. | `intelligence/explainer.py` |
| Model outage, refusal, or slowness | Timeouts, a circuit breaker (opens after 3 failures in a minute), refusal handling, and deterministic fallbacks (rule parser, template explanations). Pages never wait on a failing model. | `intelligence/llm.py` |
| Unsafe policies reaching production | Policy CI: activation requires a passing replay certification newer than the policy's last edit. Latency-critical VMs are protected by default. | `policies/` |
| Bad controller actions | The controller rate-limits reclaim per tick, backs off after any squeeze, never goes below a VM's floor, and the host agent clamps every balloon change locally as a second line of defence. | `engine/memoryos_strategy.py`, `agent/` |
| Transport security | Production forces HTTPS, secure cookies, HSTS, no-sniff, same-origin referrers, and `X-Frame-Options: DENY`. | `config/settings/production.py` |
| Crashes from bad input | Forms and API payloads are validated before use; database CheckConstraints back up form validation. | forms, `fleet/api.py`, models |
| Monitoring | Structured logs under the `memoryos` logger, an AI audit table with route, tokens, latency, and verification for every request, and `/healthz/` for uptime checks. | settings, `intelligence/models.py` |

## Known limitations

- Rate limits use the default local-memory cache, so they are per process. A
  shared cache (Redis or the database cache) makes them global.
- SQLite is fine for a demo and a small team; a fleet with many real agents posting
  every 10 seconds needs PostgreSQL and a time-series retention policy.
- The host agent talks to Firecracker over local Unix sockets and must run with
  permission to read them; it has been tested in simulate mode only.
