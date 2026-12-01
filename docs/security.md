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
| Abuse and runaway cost | One shared AI limit per user (per minute and per day) for every AI entry point, plus daily caps on paid model calls per workspace and for the whole deployment, counted from the AI audit table so they hold across processes and new sign-ups. Requests that run the digital twin (benchmarks, advances, policy CI, new twins, demo fleets) share a per-user and per-workspace limit, hosts per workspace are capped, and old telemetry is pruned after a retention window. Agent ingest is limited per key, and an agent host keeps a bounded number of VM records (VMs that stopped reporting longest ago make room). Each simulation is bounded by model constraints. The public API is limited per IP. | `common/ratelimit.py`, `config/settings/base.py`, `fleet/twin_service.py`, model CheckConstraints |
| Password guessing and sign-up floods | Sign-in attempts are limited per client IP, failed sign-ins per username, and new accounts per client IP. A throttled sign-in never checks the password. | `accounts/views.py` |
| Spoofed client addresses | Per-IP limits use the socket address. `X-Forwarded-For` is read only when `MEMORYOS_TRUSTED_PROXY_COUNT` says how many proxies append to it, and then only the entry the outermost trusted proxy wrote. | `common/ratelimit.py` |
| Prompt injection through policy text | Operator text is wrapped as untrusted data, the model can only fill a strict JSON schema, every value is re-validated server side, requests that are not policy settings are listed and ignored, and nothing is saved without a human confirming a diff. The model has no tools and cannot act. | `intelligence/policy_compiler.py` |
| Invented numbers in AI explanations | Every number in a model-written explanation is checked against the source data; if any number cannot be matched, the user sees a deterministic template explanation instead. | `intelligence/explainer.py` |
| Model outage, refusal, or slowness | Timeouts, a circuit breaker (opens after 3 failures in a minute), refusal handling, and deterministic fallbacks (rule parser, template explanations). Pages never wait on a failing model. | `intelligence/llm.py` |
| Unsafe policies reaching production | Policy CI: activation requires a passing replay certification newer than the policy's last edit. A workspace-wide policy is in force only on hosts where its latest run since that edit passed, so activating it on one host never reaches a host where it failed or never ran. Deleting a host retires the policies scoped to it instead of widening them to the whole workspace. Latency-critical VMs are protected by default. | `policies/services.py`, `policies/signals.py` |
| Bad controller actions | The controller rate-limits reclaim per tick, backs off after any squeeze, never goes below a VM's floor, and the host agent clamps every balloon change locally as a second line of defence. | `engine/memoryos_strategy.py`, `agent/` |
| Transport security | Production forces HTTPS, secure cookies, HSTS, no-sniff, same-origin referrers, and `X-Frame-Options: DENY`. | `config/settings/production.py` |
| Crashes from bad input | Forms and API payloads are validated before use (including numbers too large for a float, deeply nested JSON, and VM ids outside ASCII letters, digits, `.`, `_`, `:` and `-`); database CheckConstraints back up form validation. | forms, `fleet/api.py`, `fleet/twin_service.py`, models |
| Monitoring | Structured logs under the `memoryos` logger, an AI audit table with route, tokens, latency, and verification for every request, and `/healthz/` for uptime checks. | settings, `intelligence/models.py` |

## Known limitations

- Rate limits use the default local-memory cache, so they are per process. A
  shared cache (Redis or the database cache) makes them global. The daily caps
  on paid model calls are the exception: they count rows in the AI audit table.
- There is no email verification or CAPTCHA on sign-up; the per-IP limits and
  the paid-call caps bound what a flood of new accounts can cost.
- SQLite is fine for a demo and a small team; a fleet with many real agents posting
  every 10 seconds needs PostgreSQL and a time-series retention policy.
- The host agent talks to Firecracker over local Unix sockets and must run with
  permission to read them; it has been tested in simulate mode and once against
  real Firecracker microVMs in a lab (`docs/validation/firecracker-results.md`),
  not on a production host.
