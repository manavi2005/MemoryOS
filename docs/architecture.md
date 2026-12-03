# MemoryOS architecture

MemoryOS is a memory control plane for hosts that run Firecracker microVMs.
Firecracker backs only the guest pages a VM has touched, so memory a guest never
touches already costs the host nothing. MemoryOS forecasts how high each VM's
working set will go, as the basis for overcommitting a host to a stated risk
(estimated in the digital twin today; not yet tested on a real overcommitted host),
and uses the balloon to return memory a guest touched and no longer uses. It does both under a
**risk budget**: the operator states how often a VM may run short (for example
"at most 2% of intervals"), and MemoryOS holds that rate with an online-calibrated
forecaster instead of asking the operator to tune headroom by hand.

## What is new here

| Existing approach | What it does | What it leaves open |
|---|---|---|
| Static allocation | Give each VM a fixed size; Firecracker backs only the pages a guest touches | No way to tell how far a host can safely be overcommitted; touched pages are never returned |
| Firecracker balloon | Mechanism to take memory back | No policy: how much, from whom, when |
| Free page reporting | Returns pages the guest freed | Cannot reclaim cached or idle-but-held memory; host can overflow when many VMs grow at once |
| PSI feedback (Senpai, TMO) | Reclaims until pressure appears | Learns about a problem after tenants feel it |
| ML recommenders (Autopilot) | Predict a limit | No online guarantee when workloads drift; no pre-deployment check |

MemoryOS combines four things:

1. **Quantile forecasting** of each VM's working set over the next two ticks (a
   small gradient-boosted model on CPU, cheap enough to run every 10 seconds for
   every VM).
2. **Adaptive conformal calibration** (Gibbs and Candes, 2021) wrapped around the
   forecast, so the long-run fraction of intervals where demand exceeds the
   bound tracks the operator's risk budget even under drift.
3. **Policy CI**: a policy cannot be activated on a host until it passes a
   replay of that host's recorded telemetry plus stress scenarios in a digital
   twin.
4. **Language features that never act on their own**: plain-English policy
   compilation (validated against a schema and safety rules, shown as a diff,
   confirmed by a human) and explanations whose numbers are checked against
   the data before they are shown.

## Repository layout

```
config/            settings (base, development, production), root urls, health check
accounts/          sign in/up, workspaces, roles, login-required middleware
fleet/             hosts, microVMs, telemetry, decisions, alerts, digital-twin stepping, agent ingest API
policies/          policies, plain-English compiler UI, certification (policy CI), activation
benchmarks/        head-to-head strategy benchmarks, charts, CSV/JSON exports
intelligence/      forecaster service, Claude client, policy compiler, explainer, evaluation
engine/            pure Python (numpy, scikit-learn). No Django imports. The controller and the digital twin.
agent/             standalone host agent for Linux + Firecracker (posts telemetry, applies balloon targets)
common/            rate limiting and API auth helpers
static/, templates/  one stylesheet, chart helper, base layout
docs/              architecture, data model, evaluation, deployment, cost, security
```

## Engine contract (`engine/`)

Types live in `engine/types.py` (VMSpec, HostConfig, Observation, Decision,
Strategy, SimResult, HISTORY_TICKS). Canonical keys live in `engine/catalog.py`.

### `engine/workloads.py`
- `generate_demand(family, allocated_mib, ticks, rng) -> np.ndarray` true working set per tick, in MiB, within `[32, 0.97 * allocated]`.
- `make_fleet(scenario, n_vms, seed) -> list[VMSpec]`. Deterministic and prefix-stable: VM `i` depends only on `(scenario, seed, i)`, so the first k VMs of a larger fleet equal a k-VM fleet.
- `demand_matrix(specs, ticks, seed, start_tick=0) -> np.ndarray` of shape `(ticks, n)`. Column `i` depends only on `(seed, i, spec)`. Window-stable: `demand_matrix(s, T, seed)[a:b]` equals `demand_matrix(s, b - a, seed, start_tick=a)`.
- `SCENARIO_MIXES`: family weights, allocation sizes, and latency-critical share per scenario.

### `engine/simulator.py`
- `simulate(specs, demand, strategy, host, *, start_tick=0, initial_limits=None, initial_history=None, rng_seed=0, record_decisions=False, record_vm_series=True) -> SimResult`.
- Tick order: limits in force -> resident = min(demand, limit) for enforcing strategies -> squeeze, latency, OOM, host overflow -> Observation -> strategy.decide -> clip to [min, allocated], rate-limit (inflate_rate down, deflate_rate up) -> capacity allocator (if Σ limits > capacity, scale each limit's reclaimable part above its minimum).

### `engine/baselines.py`
`make_baseline(name, **params)` for `static`, `reactive_balloon`, `free_page_reporting`, `pressure_feedback`, plus `BASELINE_DEFAULTS`.

### `engine/forecasting.py`, `engine/conformal.py`, `engine/memoryos_strategy.py`
- `make_features(history, allocated) -> (n, F)`; `make_training_set(demand, allocated, horizon=2)`.
- `QuantileForecaster` (scikit-learn HistGradientBoostingRegressor, quantile loss) with `fit`, `predict_mib(history, allocated)`, `save(path)`, `load(path)`.
- Baseline forecasters: `LastValueForecaster`, `RollingMaxForecaster`, `EwmaForecaster`, same `predict_mib` interface.
- `train_default_forecaster(seed=0, ...) -> (QuantileForecaster, metrics)`.
- `AdaptiveConformal(n, alpha, gamma, window, adaptive)` per-VM calibration with `bound(point) -> (upper, alpha_t)` and `update(...)`.
- `MemoryOSStrategy(forecaster=None, risk_budget=0.02, headroom_pct=10, min_vm_mib=256, max_step_mib=128, protect_latency_critical=True, adaptive=True, ..., min_guest_free_mib=128)`.

### `engine/metrics.py`, `engine/replay.py`, `engine/density.py`
- `summarize(result, *, capacity_mib, static_p99_ms=None, static_peak_committed_mib=None, latency_budget_pct=5.0) -> dict` with the fields of `benchmarks.BenchmarkResult`.
- `run_comparison(specs, demand, host, strategies: dict[str, Strategy], latency_budget_pct=5.0) -> dict[str, dict]` (static always runs first as the reference).
- `downsample(result, max_points=240) -> dict` of lists for charts.
- `certify(specs, recorded_demand, host, candidate_factory, baseline_factory, *, risk_budget, latency_budget_pct, seed) -> dict` (factories are zero-argument callables returning a fresh Strategy) with `passed`, `reasons`, per-scenario rows (`recorded`, `synchronized_burst`, `drift`).
- `max_density(...)` binary search used by the evaluation, not by web requests.
  It counts static allocation as needing every allocation to fit in RAM (no
  overcommit) and counts a balloon limit as host memory freed. On a lazily-backed
  hypervisor such as Firecracker the second holds only for memory the guest had
  touched; the first real Firecracker test (Runs A and B) saved no host memory on
  average, and Runs C and D, with the changed controller, used 24.9% less host memory
  than static under the rule written before Run D, but the managed guests finished
  about 29% of the static guests' workload steps and two were squeezed to 3 and 0 MiB
  available, so at equal work the saving is an estimated 7 to 19%
  (`docs/validation/firecracker-results.md`). A lazy-static baseline, charged only
  for touched memory, is planned.

## Django services (the only places views touch the engine)

| Function | Module | Used by |
|---|---|---|
| `get_forecaster()`, `forecaster_status()` | `intelligence/forecasting_service.py` | twin, certification, benchmarks, health |
| `advance_host(host, ticks, user=None) -> dict` | `fleet/twin_service.py` | host advance button, demo fleet, seed command |
| `create_demo_fleet(workspace, user) -> list[Host]` | `fleet/demo.py` | dashboard button, `seed_demo_data` |
| `controller_step_from_ingest(host, payload) -> dict` | `fleet/twin_service.py` | agent ingest API |
| `run_benchmark(run) -> BenchmarkRun` | `benchmarks/runner.py` | benchmark form, seed command |
| `certify_policy(policy, host, user=None) -> Certification` | `policies/certification.py` | certify button |
| `compile_policy(text, workspace, user)` | `intelligence/policy_compiler.py` | policy compile page |
| `explain(kind, facts, workspace, user)` | `intelligence/explainer.py` | benchmark, certification, VM decision explanations |

## Web conventions

- Templates extend `base.html`, live in `<app>/templates/<app>/`, use only classes
  from `static/css/app.css`, and never use inline `style=` attributes. Bars use
  `<progress class="meter">`.
- Charts: views build Vega-Lite specs as Python dicts, templates emit them with
  `{{ spec|json_script:"some-id" }}` next to `<div class="chart" data-vega-spec="some-id"></div>`,
  and include `{% include "partials/vega_scripts.html" %}` in `{% block extra_js %}`.
  Spec data should load from an internal JSON endpoint by URL
  (`"data": {"url": ..., "format": {"type": "json", "property": "rows"}}`).
  A color scale with `"scheme": "memoryos-strategies"` gets the fixed strategy palette.
- Vega and the fonts are vendored in `static/vendor/` (versions, hashes and licenses in
  its README), so the Console works offline. Templates, CSS and our own scripts never load from
  another host; `fleet/tests/test_offline_assets.py` enforces it.
- Every query is scoped to `accounts.workspace.get_current_workspace(request)`;
  changes require `require_editor(request)` (viewers get 403). Objects from another
  workspace are a 404.
- Mutations are POST with CSRF; give feedback with the messages framework.
- Loops over querysets use `{% empty %}`. Links use `{% url %}` or `get_absolute_url`.
- JSON endpoints return `{"rows": [...], "meta": {...}}` for chart data, use
  `common.api_auth.api_login_required` (401 JSON, never a redirect), and set
  rate limits with `common.ratelimit.rate_limit`.
- Text in the UI and docs is plain language without em dashes.
