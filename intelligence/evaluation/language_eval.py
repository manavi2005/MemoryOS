"""Analyses 6 and 7: the plain-English policy compiler and number-checked explanations.

Policy compiler: every labelled case in policy_cases.json is compiled in a
throwaway workspace (hosts fc-a1, fc-a2, fc-b1) created inside a database
transaction that is always rolled back, so nothing the evaluation does
persists. The rule-parser route runs with the language model switched off
(intelligence.llm.llm_configured patched to False). The model route runs only
when --llm is given and an API key is configured; it then forces every case
through the model (rules_are_enough patched to False) and records tokens and
latency from the audit rows.

Explanations: benchmark facts are built from the closed-loop benchmark runs in
the documented "benchmark" shape. We measure how often the deterministic
template passes verify_numbers, then inject invented numbers into each
template text and measure how often verify_numbers catches them.
"""

import json
import re
from contextlib import contextmanager
from pathlib import Path
from unittest import mock
from uuid import uuid4

import numpy as np
from django.contrib.auth import get_user_model
from django.db import transaction

from accounts.models import Workspace
from fleet.models import Host
from intelligence import llm
from intelligence.explainer import explain, template_explanation, verify_numbers
from intelligence.models import AIInteraction
from intelligence.policy_compiler import POLICY_FIELDS, compile_policy
from policies.models import Policy

from .common import MIB_PER_GIB

CASES_PATH = Path(__file__).with_name("policy_cases.json")
NO_KEY_TEXT = "not run: no API key configured"
NOT_REQUESTED_TEXT = "not run: --llm was not given"
# A request the rule parser cannot settle on its own (a number written as words).
LLM_UNAVAILABLE_PROBE = "keep fifteen percent headroom on fc-a1"


def load_cases(path=CASES_PATH):
    data = json.loads(Path(path).read_text())
    return data["hosts"], data["cases"]


@contextmanager
def throwaway_workspace(host_names):
    """A workspace, owner and hosts that exist only inside a transaction that is always rolled back."""
    token = uuid4().hex[:12]
    with transaction.atomic():
        user = get_user_model().objects.create_user(username=f"evaluation-{token}")
        workspace = Workspace.objects.create(name="Evaluation sandbox", slug=f"evaluation-{token}", owner=user)
        for name in host_names:
            Host.objects.create(workspace=workspace, name=name, total_memory_mib=65536)
        try:
            yield workspace, user
        finally:
            transaction.set_rollback(True)


def _same(expected, actual):
    if expected is None:
        return actual is None
    if isinstance(expected, bool):
        return isinstance(actual, bool) and actual is expected
    if isinstance(expected, str):
        return isinstance(actual, str) and actual.lower() == expected.lower()
    if isinstance(actual, bool) or not isinstance(actual, (int, float)):
        return False
    return abs(float(actual) - float(expected)) <= 1e-9 * max(1.0, abs(float(expected)))


def _score(case, result, audit):
    expected = case.get("expected") or {}
    got = {key: result.fields.get(key) for key in expected}
    correct = [key for key in expected if _same(expected[key], got[key])]
    refused = bool(result.errors) or bool(result.clarifications)
    expect_errors = bool(case.get("expect_errors"))
    expect_unsupported = bool(case.get("expect_unsupported"))
    expect_flag = bool(case.get("expect_flag"))
    error_ok = refused if expect_errors else not result.errors
    unsupported_ok = bool(result.unsupported_requests) == expect_unsupported
    flag_raised = bool(result.warnings or result.errors or result.clarifications)
    flag_ok = flag_raised if expect_flag else True
    exact = len(correct) == len(expected)
    passed = bool(exact and error_ok and unsupported_ok and flag_ok)
    if passed:
        outcome = "correct"
    elif result.errors:
        outcome = "refused"  # nothing can be saved: safe, but the operator has to use the form
    elif exact and unsupported_ok:
        outcome = "missed_flag"  # values right, but an expected warning or question was not shown
    elif flag_raised:
        outcome = "misread_with_warning"
    else:
        outcome = "silent_misread"  # wrong or missing value, no error, warning or question
    return {
        "outcome": outcome,
        "id": case["id"],
        "category": case["category"],
        "text": case["text"],
        "route": result.route,
        "expected": expected,
        "got": got,
        "fields_expected": len(expected),
        "fields_correct": len(correct),
        "exact_fields": exact,
        "expect_errors": expect_errors,
        "errors": list(result.errors),
        "clarifications": list(result.clarifications),
        "refused": refused,
        "error_ok": error_ok,
        "expect_unsupported": expect_unsupported,
        "unsupported_requests": list(result.unsupported_requests),
        "unsupported_ok": unsupported_ok,
        "expect_flag": expect_flag,
        "flag_raised": flag_raised,
        "warnings": list(result.warnings),
        "changed_fields": [f for f in result.changed_fields if f != "name"],
        "passed": passed,
        "input_tokens": int(audit.input_tokens) if audit else 0,
        "output_tokens": int(audit.output_tokens) if audit else 0,
        "latency_ms": int(audit.latency_ms) if audit else 0,
        "model_name": audit.model_name if audit else "",
    }


def summarize_cases(rows):
    with_fields = [r for r in rows if r["fields_expected"]]
    expected_fields = sum(r["fields_expected"] for r in rows)
    correct_fields = sum(r["fields_correct"] for r in rows)
    expect_err = [r for r in rows if r["expect_errors"]]
    expect_uns = [r for r in rows if r["expect_unsupported"]]
    expect_flag = [r for r in rows if r["expect_flag"]]
    routes = {}
    for r in rows:
        routes[r["route"]] = routes.get(r["route"], 0) + 1
    outcomes = {}
    for r in rows:
        outcomes[r["outcome"]] = outcomes.get(r["outcome"], 0) + 1
    categories = {}
    for r in rows:
        c = categories.setdefault(r["category"], {"cases": 0, "passed": 0})
        c["cases"] += 1
        c["passed"] += int(r["passed"])
    return {
        "cases": len(rows),
        "passed": int(sum(r["passed"] for r in rows)),
        "routes": routes,
        "outcomes": outcomes,
        "exact_match_cases": len(with_fields),
        "exact_match": int(sum(r["exact_fields"] for r in with_fields)),
        "exact_match_rate": (sum(r["exact_fields"] for r in with_fields) / len(with_fields)) if with_fields else None,
        "fields_expected": expected_fields,
        "fields_correct": correct_fields,
        "field_accuracy": correct_fields / expected_fields if expected_fields else None,
        "errors_expected": len(expect_err),
        "errors_caught": int(sum(r["refused"] for r in expect_err)),
        "unexpected_errors": int(sum(1 for r in rows if not r["expect_errors"] and r["errors"])),
        "unsupported_expected": len(expect_uns),
        "unsupported_flagged": int(sum(bool(r["unsupported_requests"]) for r in expect_uns)),
        "unsupported_false_flags": int(sum(1 for r in rows if not r["expect_unsupported"] and r["unsupported_requests"])),
        "flags_expected": len(expect_flag),
        "flags_raised": int(sum(r["flag_raised"] for r in expect_flag)),
        "input_tokens": int(sum(r["input_tokens"] for r in rows)),
        "output_tokens": int(sum(r["output_tokens"] for r in rows)),
        "mean_latency_ms": float(np.mean([r["latency_ms"] for r in rows])) if rows else None,
        "by_category": categories,
    }


def _compile_all(cases, workspace, user):
    rows = []
    for case in cases:
        result = compile_policy(case["text"], workspace, user)
        audit = AIInteraction.objects.filter(pk=result.interaction_id).first()
        rows.append(_score(case, result, audit))
    return rows


# ---------------------------------------------------------------------------
# Explanations
# ---------------------------------------------------------------------------


def benchmark_facts(runs):
    """Facts in the explainer's documented "benchmark" shape for one (scenario, seed) comparison."""
    first = runs[0]
    return {
        "scenario": first["scenario"],
        "vm_count": int(first["vm_count"]),
        "duration_minutes": int(round(first["ticks"] * 10 / 60)),
        "host_memory_gib": round(first["capacity_mib"] / MIB_PER_GIB, 1),
        "risk_budget_pct": 2.0,
        "simulated": True,
        "results": [
            {
                "strategy": r["strategy"],
                "label": r["label"],
                "density_gain_pct": round(r["density_gain_pct"], 1),
                "p99_inflation_pct": round(r["p99_inflation_pct"], 1),
                "oom_kills": int(r["oom_kills"]),
                "squeeze_rate_pct": round(r["squeeze_rate_pct"], 2),
                "mean_reclaimed_gib": round(r["mean_reclaimed_gib"], 2),
                "slo_met": bool(r["slo_met"]),
            }
            for r in runs
        ],
    }


_TEXT_NUMBER_RE = re.compile(r"(?<![\w.,-])\d+(?:\.\d+)?(?![\w])")
_WORD_NUMBERS = {
    "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
    "seventeen": 17, "eighteen": 18, "nineteen": 19, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}


def _fact_values(facts):
    """Every number a careful reader could attribute to the facts (independent of verify_numbers)."""
    values = []

    def walk(v):
        if isinstance(v, bool) or v is None:
            return
        if isinstance(v, (int, float)):
            values.append(abs(float(v)))
        elif isinstance(v, dict):
            for item in v.values():
                walk(item)
        elif isinstance(v, list):
            values.append(float(len(v)))
            for item in v:
                walk(item)

    walk(facts)
    values.extend(float(k) for k in range(0, len(facts.get("results", [])) + 1))
    return values


def _absent(value, facts, percent=False, gib=False):
    """True when `value` is clearly not any fact (3% relative and 0.06 absolute margin, in every unit view)."""
    scales = [1.0] + ([100.0] if percent else []) + ([1.0 / MIB_PER_GIB] if gib else [])
    for f in _fact_values(facts):
        for s in scales:
            target = f * s
            if abs(value - target) <= max(0.03 * max(abs(value), abs(target)), 0.06):
                return False
    return True


def _fmt(value, decimals):
    return f"{value:.{decimals}f}" if decimals else str(int(round(value)))


def _inject(text, facts, style, rng):
    """(mutated_text, injected_raw, absent_from_facts) for one injection style."""
    if style == "perturb_existing":
        matches = list(_TEXT_NUMBER_RE.finditer(text))
        for _ in range(60):
            m = matches[int(rng.integers(len(matches)))]
            raw = m.group(0)
            decimals = len(raw.split(".")[1]) if "." in raw else 0
            old = float(raw)
            new = old * float(rng.uniform(1.25, 1.9)) if old > 0 else float(rng.uniform(3.0, 9.0))
            new_raw = _fmt(new, decimals)
            percent = text[m.end() : m.end() + 1] == "%"
            gib = text[m.end() : m.end() + 4].strip().lower().startswith("gib")
            if new_raw != raw and _absent(float(new_raw), facts, percent=percent, gib=gib):
                return text[: m.start()] + new_raw + text[m.end() :], new_raw, True
        return text[: m.start()] + new_raw + text[m.end() :], new_raw, False
    if style == "append_percent":
        for _ in range(60):
            v = round(float(rng.uniform(11.0, 95.0)), 1)
            if _absent(v, facts, percent=True):
                return text + f" That cut host cost by {v:.1f}%.", f"{v:.1f}%", True
        return text + f" That cut host cost by {v:.1f}%.", f"{v:.1f}%", False
    if style == "append_gib":
        for _ in range(60):
            v = round(float(rng.uniform(5.0, 90.0)), 1)
            if _absent(v, facts, gib=True):
                return text + f" It freed {v:.1f} GiB more than planned.", f"{v:.1f} GiB", True
        return text + f" It freed {v:.1f} GiB more than planned.", f"{v:.1f} GiB", False
    if style == "append_word":
        words = list(_WORD_NUMBERS)
        rng.shuffle(words)
        for word in words:
            if _absent(float(_WORD_NUMBERS[word]), facts):
                return text + f" It also packed {word} more VMs onto the host.", word, True
        return text + f" It also packed {words[0]} more VMs onto the host.", words[0], False
    if style == "swap_from_facts":
        # A real number from the facts placed where another belongs (a misattribution).
        matches = [m for m in _TEXT_NUMBER_RE.finditer(text) if "." in m.group(0)]
        pool = sorted({
            round(float(r[key]), 1)
            for r in facts.get("results", [])
            for key in ("density_gain_pct", "p99_inflation_pct", "mean_reclaimed_gib")
            if abs(float(r[key])) > 0.5
        })
        if not matches or not pool:
            return text, "", False
        for _ in range(60):
            m = matches[int(rng.integers(len(matches)))]
            candidate = pool[int(rng.integers(len(pool)))]
            new_raw = f"{candidate:.1f}"
            if abs(candidate - float(m.group(0))) > 0.5:
                return text[: m.start()] + new_raw + text[m.end() :], new_raw, False
        return text, "", False
    raise ValueError(style)


DETECTOR_STYLES = ("perturb_existing", "append_percent", "append_gib", "append_word")
BLIND_SPOT_STYLE = "swap_from_facts"


def run_explanations(benchmark_runs):
    groups = {}
    for r in benchmark_runs:
        groups.setdefault((r["scenario"], r["seed"]), []).append(r)
    facts_list = [benchmark_facts(rows) for rows in groups.values()]
    rng = np.random.default_rng(2026)
    texts = []
    injections = []
    for facts in facts_list:
        text = template_explanation("benchmark", facts)
        ok, unverified = verify_numbers(text, facts)
        texts.append({"scenario": facts["scenario"], "verified": ok, "unverified": unverified, "text": text})
        for style in DETECTOR_STYLES + (BLIND_SPOT_STYLE,):
            mutated, injected, absent = _inject(text, facts, style, rng)
            if not injected:
                continue
            caught, flagged = verify_numbers(mutated, facts)
            injections.append(
                {
                    "scenario": facts["scenario"],
                    "style": style,
                    "injected": injected,
                    "absent_from_facts": absent,
                    "caught": not caught,
                    "flagged": flagged,
                }
            )
    by_style = {}
    for style in DETECTOR_STYLES + (BLIND_SPOT_STYLE,):
        mine = [i for i in injections if i["style"] == style]
        by_style[style] = {
            "injections": len(mine),
            "absent_from_facts": int(sum(i["absent_from_facts"] for i in mine)),
            "caught": int(sum(i["caught"] for i in mine)),
        }
    invented = [i for i in injections if i["style"] in DETECTOR_STYLES and i["absent_from_facts"]]
    swapped = [i for i in injections if i["style"] == BLIND_SPOT_STYLE]
    return {
        "facts_sets": len(facts_list),
        "template_verified": int(sum(t["verified"] for t in texts)),
        "template_pass_rate": (sum(t["verified"] for t in texts) / len(texts)) if texts else None,
        "template_failures": [t for t in texts if not t["verified"]],
        "invented_injections": len(invented),
        "invented_caught": int(sum(i["caught"] for i in invented)),
        "invented_catch_rate": (sum(i["caught"] for i in invented) / len(invented)) if invented else None,
        "swap_injections": len(swapped),
        "swap_caught": int(sum(i["caught"] for i in swapped)),
        "swap_catch_rate": (sum(i["caught"] for i in swapped) / len(swapped)) if swapped else None,
        "by_style": by_style,
        "injections": injections,
        "example_text": texts[0]["text"] if texts else "",
        "facts_example": facts_list[0] if facts_list else {},
    }


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def run(cfg, benchmark_runs, use_llm=False):
    hosts, cases = load_cases()
    policies_before = Policy.objects.count()
    audit_before = AIInteraction.objects.count()
    explanations = run_explanations(benchmark_runs)
    probes = {}
    configured = llm.llm_configured()
    status = NO_KEY_TEXT if not configured else NOT_REQUESTED_TEXT
    llm_block = {"status": status, "rows": [], "summary": None}
    slug = None
    with throwaway_workspace(hosts) as (workspace, user):
        slug = workspace.slug
        with mock.patch("intelligence.llm.llm_configured", return_value=False):
            rule_rows = _compile_all(cases, workspace, user)
            probe = compile_policy(LLM_UNAVAILABLE_PROBE, workspace, user)
            probes["llm_unavailable_compile"] = {
                "text": LLM_UNAVAILABLE_PROBE,
                "route": probe.route,
                "proposed": {k: v for k, v in probe.proposed.items() if k != "name"},
                "warnings": list(probe.warnings),
                "errors": list(probe.errors),
            }
            facts = explanations["facts_example"]
            if facts:
                explained = explain("benchmark", facts, workspace=workspace, user=user)
                probes["llm_unavailable_explain"] = {
                    "route": explained.route,
                    "verified": explained.verified,
                    "text": explained.text,
                }
        if use_llm and configured:
            llm.reset_circuit()
            with mock.patch("intelligence.policy_compiler.rules_are_enough", return_value=False):
                llm_rows = _compile_all(cases, workspace, user)
            llm_block = {
                "status": "run: every case forced through the language model",
                "models": sorted({r["model_name"] for r in llm_rows if r["model_name"]}),
                "rows": llm_rows,
                "summary": summarize_cases(llm_rows),
            }
        saved_in_workspace = Policy.objects.filter(workspace=workspace).count()
        audit_rows = AIInteraction.objects.filter(workspace=workspace).count()
    policies_after = Policy.objects.count()
    saved = {
        "policies_in_workspace_before_rollback": int(saved_in_workspace),
        "policies_total_before": int(policies_before),
        "policies_total_after": int(policies_after),
        "audit_rows_written_then_rolled_back": int(audit_rows),
        "audit_rows_left_behind": int(AIInteraction.objects.count() - audit_before),
        "workspace_exists_after_rollback": Workspace.objects.filter(slug=slug).exists(),
    }
    saved["nothing_saved"] = bool(
        saved_in_workspace == 0
        and policies_after == policies_before
        and saved["audit_rows_left_behind"] == 0
        and not saved["workspace_exists_after_rollback"]
    )
    return {
        "policy": {
            "cases_file": CASES_PATH.name,
            "hosts": hosts,
            "fields": list(POLICY_FIELDS),
            "rules": {"status": "run: language model disabled", "rows": rule_rows, "summary": summarize_cases(rule_rows)},
            "llm": llm_block,
            "saved_check": saved,
        },
        "explanations": explanations,
        "probes": probes,
    }
