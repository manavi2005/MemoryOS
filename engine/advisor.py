"""Capacity advisor: how far a host pool can overcommit memory at a chosen risk.

Observe only. Nothing here changes a host, a VM or a balloon. It reads memory
history and answers one question: "how many VMs like these can one host carry
before the chance that it runs short in a 10-second interval passes the risk I
chose, and how does that compare with no overcommit at all?"

Pure numpy, no Django. The Console page (fleet/advisor.py) loads the traces and
calls advise(); docs/capacity-advisor.md explains the method for operators.

Inputs
------
One memory-in-use trace per VM, one value per 10-second interval in MiB (NaN
for a missing reading), that VM's allocation, and the usable memory of the host
to plan for. Index 0 of every trace is the first interval of its host's
history, so VMs of one host share a clock. For Firecracker agent hosts the
caller passes the process RSS (backed_mib) when the agent reports it, otherwise
the guest's demand; for digital-twin hosts, the simulated demand.

Method
------
1. Cleaning. A VM with readings in fewer than half of its intervals, or fewer
   than MIN_TRACE_TICKS readings, is left out. Other gaps are filled with the
   VM's previous reading (its first reading before it starts). Each trace is
   divided by its allocation, so it reads as the share of the allocation in
   use. With RSS it can pass 1.0 a little, because RSS includes the VMM's own
   memory.
2. A simulated host has N slots of the pool's mean allocation A. Each slot
   follows one trace, drawn at random with replacement, with a chance
   proportional to that VM's allocation, so the mix of memory (not the mix of
   VM counts) is what gets packed. A slot uses A x share(t) in interval t.
3. Host risk event: an interval in which the slots together use more than the
   host's usable capacity C.
4. Two ways to line the slots up in time:
   - aligned: every trace on its own recorded clock, so bursts that happened
     together stay together, and a trace drawn twice moves in lockstep with
     itself. Where a drawn trace has no data (its host's history is shorter)
     that interval is not counted.
   - shuffled: each trace starts at a random point of its own history and wraps
     around. This assumes the VMs are independent of one another.
5. For each N, B simulated hosts (default 200). Each host gives the share of
   its intervals with an event. P(event), the chance that a random interval on
   a random host built this way runs short, is estimated by the mean of those
   shares. Its 90% confidence band is mean +/- 1.645 standard errors, the
   standard error being the spread of the B shares divided by sqrt(B); the
   upper end is the upper confidence bound. The page also shows the 95th
   percentile of the B shares: how the unlucky hosts fare.
6. The recommended N for risk r is the largest N whose upper confidence bound
   is at or below r, found separately for both scenarios; the smaller of the
   two is the recommendation. Draws are nested (host N + 1 is host N plus one
   slot) and memory is never negative, so each host's share of events can only
   grow with N. The search is therefore a scan from N = 1 that stops soon after
   every scenario has passed the largest risk asked for; the answer for r is
   the last N before the first one above r.
7. Overcommit ratio at this risk = N x A / C. Static (no overcommit) count =
   floor(C / A). Gain = N minus the static count.
8. Backtest, the honesty check: choose N on the first half of the history
   (same method), then measure P(event) of that N on the second half, which
   the choice never saw, under both scenarios, and keep the worse. The page
   shows target against realised: "met" at or below the target, "near" up to
   1.5 times it, "missed" beyond. Both halves use the same random host
   compositions, so the difference comes from time, not from the draw. It
   tests stability over time on the same VMs, not new VMs.

What the band is and is not
---------------------------
The confidence band covers the Monte Carlo error and the luck of which VMs
were drawn, given the history. It does not cover the history itself being
short or unrepresentative: the backtest is the check on that.

A history of T intervals holds only T moments in time. Rates far below 1 in T
come from combining VMs in ways the history never showed together, which is an
extrapolation. Roughly 3 / r intervals of history are needed before a risk of r
is more than that; the result carries this as `history_needed_ticks` and a
weak flag.

Events are not spread evenly: in a pool with rare joint bursts most simulated
hosts never run short and a few run short often, so the 95th percentile host
can sit below the mean. That is why the recommendation uses the mean's upper
bound and not a percentile.

Known limits: one host size (the answer for a much larger host is usually
higher under the shuffled scenario and about the same under the aligned one);
no VM churn model (a slot keeps one trace for the whole history); duplicates in
the aligned scenario make small pools look more correlated than a real fleet;
Firecracker RSS without reclaim only rises during a VM's life, so a shuffled
trace that wraps around starts again from boot.
"""

from __future__ import annotations

import dataclasses
import math

import numpy as np

TICK_SECONDS = 10
RISK_LEVELS = (1e-2, 1e-3, 1e-4)
DEFAULT_REPLICATES = 200
DEFAULT_SEED = 0
Z_ONE_SIDED_95 = 1.645  # the 90% band's ends are one-sided 95% bounds
WORST_HOST_PERCENTILE = 95.0
SCENARIOS = ("aligned", "shuffled")

MIN_TRACE_TICKS = 30  # a VM needs at least 5 minutes of readings to join the pool
MIN_COVERAGE = 0.5  # and readings in at least half of its intervals
MIN_HISTORY_TICKS = 60  # below 10 minutes of history per VM there is no estimate at all
WEAK_HISTORY_TICKS = 360  # below 1 hour the estimate is flagged weak
SMALL_POOL_VMS = 4
MAX_RATIO = 20.0  # the scan stops at a 20x overcommit ratio
EVENTS_PER_RISK = 3.0  # about 3 / r intervals are needed before a risk of r is more than an extrapolation
NEAR_FACTOR = 1.5  # a backtest up to 1.5 times its target is "near", beyond that "missed"


class AdvisorError(ValueError):
    """A plain-language reason the advisor cannot answer for this pool."""


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class ScenarioAnswer:
    """The largest safe N under one scenario, with the event rates at that N."""

    scenario: str
    n: int
    ratio: float
    mean_rate: float  # estimated P(event)
    lower_rate: float  # 90% confidence band on P(event)
    upper_rate: float
    worst_host_rate: float  # 95th percentile of the simulated hosts' shares
    events: int  # short intervals seen across the simulated hosts at N
    intervals: int  # host-intervals counted at N (fewer for aligned when histories differ in length)
    capped: bool


@dataclasses.dataclass(frozen=True)
class Backtest:
    """N chosen on the first half of the history, measured on the second half."""

    target: float
    n_train: int
    ratio_train: float
    train_ticks: int
    test_ticks: int
    realised: dict  # scenario -> {"mean", "lower", "upper", "worst", "events", "intervals"}
    realised_rate: float  # the worse of the two scenarios' mean rates
    met: bool  # realised at or below the target
    verdict: str  # "met", "near" (at most NEAR_FACTOR times the target) or "missed"
    capped: bool


@dataclasses.dataclass(frozen=True)
class LevelAnswer:
    """The advice at one risk level."""

    risk: float
    aligned: ScenarioAnswer
    shuffled: ScenarioAnswer
    n: int  # the recommendation: the smaller of the two scenarios
    ratio: float
    binding: str  # which scenario set it ("aligned", "shuffled" or "both")
    capped: bool  # the search stopped at MAX_RATIO first, so n is a lower bound
    gain_vms: int
    history_needed_ticks: int
    weak: bool
    backtest: Backtest | None


@dataclasses.dataclass(frozen=True)
class Advice:
    capacity_mib: float
    mean_allocation_mib: float
    static_n: int
    static_ratio: float
    pool_vms: int
    dropped_vms: int
    readings: int
    filled_readings: int
    window_ticks: int
    median_trace_ticks: int
    vm_hours: float
    replicates: int
    seed: int
    levels: dict  # risk -> LevelAnswer
    curve: list  # rows per N: n, ratio, then mean, upper and worst-host rates per scenario
    warnings: list
    backtest_note: str

    @property
    def window_hours(self):
        return self.window_ticks * TICK_SECONDS / 3600.0

    @property
    def median_trace_hours(self):
        return self.median_trace_ticks * TICK_SECONDS / 3600.0

    def to_dict(self):
        return dataclasses.asdict(self) | {
            "window_hours": self.window_hours,
            "median_trace_hours": self.median_trace_hours,
        }


# ---------------------------------------------------------------------------
# Pool preparation
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class _Pool:
    values: np.ndarray  # (P, T) share of allocation; NaN past each trace's end
    lengths: np.ndarray  # (P,) intervals of data per trace, from index 0
    allocations: np.ndarray  # (P,) MiB
    weights: np.ndarray  # (P,) draw probabilities, proportional to allocation

    @property
    def size(self):
        return int(self.values.shape[0])

    @property
    def window(self):
        return int(self.values.shape[1]) if self.size else 0


def _fill(trace):
    """Forward-fill NaN with the previous reading; leading NaN take the first reading."""
    valid = np.isfinite(trace)
    positions = np.where(valid, np.arange(trace.size), 0)
    np.maximum.accumulate(positions, out=positions)
    filled = trace[positions]
    first = int(np.argmax(valid))
    filled[:first] = trace[first]
    return filled


def _clean(traces, allocations, min_trace_ticks, min_coverage):
    """Filled share-of-allocation traces plus counts: (shares, allocations, dropped, readings, filled)."""
    if len(traces) != len(allocations):
        raise AdvisorError("Each trace needs exactly one allocation.")
    shares, kept_alloc = [], []
    dropped = readings = filled = 0
    for trace, alloc in zip(traces, allocations):
        x = np.asarray(trace, dtype=np.float64).ravel()
        alloc = float(alloc)
        valid = np.isfinite(x)
        count = int(valid.sum())
        if not math.isfinite(alloc) or alloc <= 0 or x.size == 0 or count < min_trace_ticks or count < min_coverage * x.size:
            dropped += 1
            continue
        x = _fill(np.where(valid, np.maximum(x, 0.0), np.nan))
        shares.append(x / alloc)
        kept_alloc.append(alloc)
        readings += count
        filled += int(x.size - count)
    return shares, np.asarray(kept_alloc, dtype=np.float64), dropped, readings, filled


def _pack(shares, allocations):
    if not shares:
        return _Pool(np.zeros((0, 0)), np.zeros(0, dtype=np.int64), np.zeros(0), np.zeros(0))
    lengths = np.asarray([s.size for s in shares], dtype=np.int64)
    values = np.full((len(shares), int(lengths.max())), np.nan)
    for i, s in enumerate(shares):
        values[i, : s.size] = s
    weights = allocations / allocations.sum()
    return _Pool(values, lengths, allocations, weights)


# ---------------------------------------------------------------------------
# Monte Carlo scan
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class _Scan:
    """Per-N statistics for both scenarios. Index 0 of every list is N = 1."""

    mean: dict
    lower: dict
    upper: dict
    worst: dict
    events: dict
    intervals: dict
    capped: bool

    @property
    def n_max(self):
        return len(self.mean["aligned"])

    def answer(self, scenario, risk):
        """(N, capped) for one scenario: the last N before the first whose upper bound passes `risk`."""
        upper = np.asarray(self.upper[scenario])
        above = np.nonzero(upper > risk)[0]
        if above.size:
            return int(above[0]), False  # index i holds N = i + 1, so N = i is the last one at or below risk
        return self.n_max, self.capped

    def at(self, scenario, n):
        """{"mean", "lower", "upper", "worst", "events", "intervals"} at N (all zero at N = 0)."""
        keys = ("mean", "lower", "upper", "worst", "events", "intervals")
        if n <= 0:
            return {key: 0 if key in ("events", "intervals") else 0.0 for key in keys}
        return {key: getattr(self, key)[scenario][n - 1] for key in keys}


def _scan(pool, slots_capacity, replicates, seed, stop_rate=None, n_fixed=None, n_cap=None):
    """
    Add one slot at a time to `replicates` simulated hosts, under both scenarios,
    and record each N's event rates.

    slots_capacity is C / A: the host runs short when the summed shares pass it.
    With n_fixed, scan exactly that many slots. Otherwise stop a little after both
    scenarios' upper bounds pass stop_rate, or at n_cap (then capped is True).
    """
    rng = np.random.default_rng(seed)
    b = int(replicates)
    window = pool.window
    t = np.arange(window)
    sum_aligned = np.zeros((b, window))
    sum_shuffled = np.zeros((b, window))
    stats = {key: {s: [] for s in SCENARIOS} for key in ("mean", "lower", "upper", "worst", "events", "intervals")}
    limit = int(n_fixed) if n_fixed is not None else int(n_cap)
    stop_at = None
    capped = False

    def record(scenario, short, counted):
        rates = short / np.maximum(counted, 1)
        mean = float(rates.mean())
        half_width = Z_ONE_SIDED_95 * float(rates.std(ddof=1)) / math.sqrt(b)
        stats["mean"][scenario].append(mean)
        stats["lower"][scenario].append(max(0.0, mean - half_width))
        stats["upper"][scenario].append(mean + half_width)
        stats["worst"][scenario].append(float(np.percentile(rates, WORST_HOST_PERCENTILE)))
        stats["events"][scenario].append(int(short.sum()))
        stats["intervals"][scenario].append(int(counted.sum()))

    for n in range(1, limit + 1):
        idx = rng.choice(pool.size, size=b, p=pool.weights)
        start = (rng.random(b) * pool.lengths[idx]).astype(np.int64)

        sum_aligned += pool.values[idx]
        counted = np.isfinite(sum_aligned)
        record("aligned", ((sum_aligned > slots_capacity) & counted).sum(axis=1), counted.sum(axis=1))

        columns = (t[None, :] + start[:, None]) % pool.lengths[idx][:, None]
        sum_shuffled += pool.values[idx[:, None], columns]
        record("shuffled", (sum_shuffled > slots_capacity).sum(axis=1), np.full(b, window))

        if n_fixed is None and stop_at is None:
            if all(stats["upper"][s][-1] > stop_rate for s in SCENARIOS):
                stop_at = n + max(2, int(math.ceil(0.1 * n)))  # a few more points for the chart
        if stop_at is not None and n >= stop_at:
            break
    else:
        capped = n_fixed is None and stop_at is None

    return _Scan(capped=capped, **stats)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def backtest_verdict(realised, target):
    """'met' at or below the target, 'near' up to NEAR_FACTOR times it, otherwise 'missed'."""
    if realised <= target:
        return "met"
    return "near" if realised <= NEAR_FACTOR * target else "missed"


def history_needed_ticks(risk):
    """About how many intervals of history a risk of `risk` needs before it is more than an extrapolation."""
    return int(math.ceil(EVENTS_PER_RISK / float(risk)))


def _level(scan, risk, mean_alloc, capacity, static_n, weak_ticks, backtest):
    answers = {}
    for scenario in SCENARIOS:
        n, capped = scan.answer(scenario, risk)
        at = scan.at(scenario, n)
        answers[scenario] = ScenarioAnswer(
            scenario=scenario,
            n=n,
            ratio=n * mean_alloc / capacity,
            mean_rate=at["mean"],
            lower_rate=at["lower"],
            upper_rate=at["upper"],
            worst_host_rate=at["worst"],
            events=at["events"],
            intervals=at["intervals"],
            capped=capped,
        )
    n_aligned, n_shuffled = answers["aligned"].n, answers["shuffled"].n
    n = min(n_aligned, n_shuffled)
    binding = "both" if n_aligned == n_shuffled else ("aligned" if n_aligned < n_shuffled else "shuffled")
    needed = history_needed_ticks(risk)
    return LevelAnswer(
        risk=float(risk),
        aligned=answers["aligned"],
        shuffled=answers["shuffled"],
        n=n,
        ratio=n * mean_alloc / capacity,
        binding=binding,
        capped=all(answers[s].capped for s in SCENARIOS if answers[s].n == n),
        gain_vms=n - static_n,
        history_needed_ticks=needed,
        weak=weak_ticks < needed,
        backtest=backtest,
    )


def _backtests(shares, allocations, window, risks, slots_capacity, mean_alloc, capacity, replicates, seed, n_cap):
    """Backtest per risk, or ({}, reason) when the halves are too short."""
    mid = window // 2
    first, second = [], []
    first_alloc, second_alloc = [], []
    for share, alloc in zip(shares, allocations):
        head, tail = share[:mid], share[mid:]
        if head.size >= MIN_TRACE_TICKS:
            first.append(head)
            first_alloc.append(alloc)
        if tail.size >= MIN_TRACE_TICKS:
            second.append(tail)
            second_alloc.append(alloc)
    if not first or not second:
        return {}, (
            f"No backtest: each half of the history needs at least {MIN_TRACE_TICKS} intervals "
            f"({MIN_TRACE_TICKS * TICK_SECONDS // 60} minutes) for some VM."
        )
    train = _pack(first, np.asarray(first_alloc))
    test = _pack(second, np.asarray(second_alloc))
    train_scan = _scan(train, slots_capacity, replicates, seed, stop_rate=max(risks), n_cap=n_cap)
    chosen = {}
    for risk in risks:
        picks = [train_scan.answer(s, risk) for s in SCENARIOS]
        n_train = min(n for n, _capped in picks)
        chosen[risk] = (n_train, all(capped for n, capped in picks if n == n_train))
    n_test = max(1, max(n for n, _capped in chosen.values()))
    # The same seed gives the same host compositions on both halves, so the
    # difference between them comes from time, not from the luck of the draw.
    test_scan = _scan(test, slots_capacity, replicates, seed, n_fixed=n_test)
    out = {}
    for risk in risks:
        n_train, capped = chosen[risk]
        realised = {scenario: test_scan.at(scenario, n_train) for scenario in SCENARIOS}
        worst = max(realised[s]["mean"] for s in SCENARIOS)
        out[risk] = Backtest(
            target=float(risk),
            n_train=n_train,
            ratio_train=n_train * mean_alloc / capacity,
            train_ticks=train.window,
            test_ticks=test.window,
            realised=realised,
            realised_rate=worst,
            met=worst <= risk,
            verdict=backtest_verdict(worst, risk),
            capped=capped,
        )
    return out, ""


def advise(
    traces,
    allocations,
    capacity_mib,
    risks=RISK_LEVELS,
    replicates=DEFAULT_REPLICATES,
    seed=DEFAULT_SEED,
    backtest=True,
    min_trace_ticks=MIN_TRACE_TICKS,
    min_coverage=MIN_COVERAGE,
):
    """
    The advice for one pool of VM memory traces on hosts of `capacity_mib` usable memory.

    traces: sequence of 1-D arrays, MiB in use per 10-second interval, NaN where missing.
    allocations: each VM's allocation in MiB. risks: event rates per interval to answer for.
    Raises AdvisorError when the pool cannot support any estimate.
    """
    capacity = float(capacity_mib)
    if not math.isfinite(capacity) or capacity <= 0:
        raise AdvisorError("The host has no usable memory to plan for.")
    risks = tuple(sorted({float(r) for r in risks}, reverse=True))
    if not risks or any(not (0 < r < 1) for r in risks):
        raise AdvisorError("Each risk must be between 0 and 1.")
    if int(replicates) < 20:
        raise AdvisorError("Use at least 20 simulated hosts per step.")
    if len(traces) == 0:
        raise AdvisorError("The pool has no VMs with memory history.")

    shares, allocs, dropped, readings, filled = _clean(traces, allocations, min_trace_ticks, min_coverage)
    if not shares:
        raise AdvisorError(
            f"No VM has enough history: each needs readings in at least {min_trace_ticks} intervals "
            f"and in at least {int(min_coverage * 100)}% of its intervals."
        )
    pool = _pack(shares, allocs)
    median_ticks = int(np.median(pool.lengths))
    if median_ticks < MIN_HISTORY_TICKS:
        raise AdvisorError(
            f"Not enough history yet: the typical VM has {median_ticks} intervals "
            f"({median_ticks * TICK_SECONDS // 60} minutes); the advisor needs at least {MIN_HISTORY_TICKS} "
            f"({MIN_HISTORY_TICKS * TICK_SECONDS // 60} minutes)."
        )

    # Slot size: the pool's plain mean allocation, so the static count is floor(C / mean allocation).
    mean_alloc = float(allocs.mean())
    slots_capacity = capacity / mean_alloc
    static_n = int(math.floor(slots_capacity))
    n_cap = max(1, int(math.ceil(MAX_RATIO * slots_capacity)))

    warnings = []
    if pool.size < SMALL_POOL_VMS:
        warnings.append(
            f"Only {pool.size} VM{'s' if pool.size != 1 else ''} in the pool. Every simulated host repeats the "
            "same few traces, so the result says little about a real fleet."
        )
    if median_ticks < WEAK_HISTORY_TICKS:
        warnings.append(
            f"Weak estimate: the typical VM has {median_ticks * TICK_SECONDS // 60} minutes of history, "
            f"less than the {WEAK_HISTORY_TICKS * TICK_SECONDS // 3600} hour the advisor wants."
        )
    if dropped:
        warnings.append(
            f"{dropped} VM{'s' if dropped != 1 else ''} left out: too few readings "
            f"(under {min_trace_ticks}, or under {int(min_coverage * 100)}% of the intervals)."
        )
    if static_n == 0:
        warnings.append("The pool's mean allocation is larger than the host, so not even one VM fits without overcommit.")

    scan = _scan(pool, slots_capacity, replicates, seed, stop_rate=max(risks), n_cap=n_cap)
    if scan.capped:
        warnings.append(
            f"The search stopped at a {MAX_RATIO:g}x overcommit ratio without reaching the risk, "
            "so the answers marked 'at least' are lower bounds. Traces this low look idle or incomplete."
        )

    tests, backtest_note = ({}, "Backtest not run.") if not backtest else _backtests(
        shares, allocs, pool.window, risks, slots_capacity, mean_alloc, capacity, replicates, seed, n_cap
    )

    levels = {
        risk: _level(scan, risk, mean_alloc, capacity, static_n, median_ticks, tests.get(risk)) for risk in risks
    }
    curve = []
    for i in range(scan.n_max):
        row = {"n": i + 1, "ratio": (i + 1) * mean_alloc / capacity}
        for scenario in SCENARIOS:
            row[f"{scenario}_mean"] = scan.mean[scenario][i]
            row[f"{scenario}_upper"] = scan.upper[scenario][i]
            row[f"{scenario}_worst"] = scan.worst[scenario][i]
        curve.append(row)
    return Advice(
        capacity_mib=capacity,
        mean_allocation_mib=mean_alloc,
        static_n=static_n,
        static_ratio=static_n * mean_alloc / capacity,
        pool_vms=pool.size,
        dropped_vms=dropped,
        readings=readings,
        filled_readings=filled,
        window_ticks=pool.window,
        median_trace_ticks=median_ticks,
        vm_hours=float(pool.lengths.sum()) * TICK_SECONDS / 3600.0,
        replicates=int(replicates),
        seed=int(seed),
        levels=levels,
        curve=curve,
        warnings=warnings,
        backtest_note=backtest_note,
    )
