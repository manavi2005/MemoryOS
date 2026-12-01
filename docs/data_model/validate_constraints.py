"""Try to break every database constraint and delete rule, and log what happened.

Runs against a throwaway test database (never db.sqlite3) and writes
constraint_validation.md next to this file.

Usage (from the repository root):
    python docs/data_model/validate_constraints.py
"""

import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.development")

import django  # noqa: E402

django.setup()

from django.contrib.auth import get_user_model  # noqa: E402
from django.core.exceptions import ValidationError  # noqa: E402
from django.db import IntegrityError, transaction  # noqa: E402
from django.db.models import ProtectedError  # noqa: E402
from django.test.runner import DiscoverRunner  # noqa: E402
from django.test.utils import setup_test_environment, teardown_test_environment  # noqa: E402

ROWS = []


def attempt(constraint, description, action, expect="rejected"):
    """Run `action` in a savepoint; record whether the database rejected it."""
    outcome, detail = "accepted", ""
    try:
        with transaction.atomic():
            action()
    except (IntegrityError, ValidationError, ProtectedError) as exc:
        outcome, detail = "rejected", f"{type(exc).__name__}: {str(exc).splitlines()[0][:90]}"
    ok = outcome == expect
    ROWS.append((constraint, description, expect, outcome, detail, ok))


def run():
    from accounts.models import Membership, Workspace
    from benchmarks.models import BenchmarkResult, BenchmarkRun
    from fleet.models import Alert, ControllerDecision, Host, HostSample, MicroVM, VMSample
    from policies.models import Policy

    User = get_user_model()
    owner = User.objects.create_user("owner", password="unused-test-password")
    other = User.objects.create_user("other", password="unused-test-password")
    ws = Workspace.objects.create(name="Test fleet", slug="test-fleet", owner=owner)
    ws2 = Workspace.objects.create(name="Other fleet", slug="other-fleet", owner=other)
    Membership.objects.create(user=owner, workspace=ws, role="owner")
    host = Host.objects.create(workspace=ws, name="fc-a1", total_memory_mib=65536)
    vm = MicroVM.objects.create(host=host, vm_id="vm-0001", workload="web", allocated_mib=4096)
    HostSample.objects.create(host=host, tick=0, used_mib=1000, committed_mib=4096)
    VMSample.objects.create(vm=vm, tick=0, demand_mib=900, limit_mib=4096, resident_mib=900)
    policy = Policy.objects.create(workspace=ws, name="Balanced", host=host)
    run_ = BenchmarkRun.objects.create(workspace=ws, name="Run", scenario="web_mix")
    result_kwargs = dict(
        run=run_, strategy="static", mean_reclaimed_mib=0, peak_committed_mib=1, effective_density=1,
        density_gain_pct=0, p99_latency_ms=20, p99_inflation_pct=0, oom_kills=0, squeeze_rate=0,
        host_overflow_ticks=0, slo_met=True,
    )
    BenchmarkResult.objects.create(**result_kwargs)

    attempt("unique_membership", "Add the same user to the same workspace twice",
            lambda: Membership.objects.create(user=owner, workspace=ws, role="viewer"))
    attempt("membership_role_valid", "Store an unknown role",
            lambda: Membership.objects.create(user=other, workspace=ws, role="superadmin"))
    attempt("unique_host_name_per_workspace", "Two hosts named fc-a1 in one workspace",
            lambda: Host.objects.create(workspace=ws, name="fc-a1", total_memory_mib=1024 * 64))
    attempt("unique_host_name_per_workspace", "Same host name in a different workspace (allowed)",
            lambda: Host.objects.create(workspace=ws2, name="fc-a1", total_memory_mib=1024 * 64), expect="accepted")
    attempt("host_reserved_below_total", "Reserve more memory than the host has",
            lambda: Host.objects.create(workspace=ws, name="tiny", total_memory_mib=1024, reserved_memory_mib=2048))
    attempt("unique_vm_id_per_host", "Two VMs with the same id on one host",
            lambda: MicroVM.objects.create(host=host, vm_id="vm-0001", workload="web", allocated_mib=1024))
    attempt("vm_min_not_above_allocated", "Floor above the allocation",
            lambda: MicroVM.objects.create(host=host, vm_id="vm-x", workload="web", allocated_mib=512, min_mib=1024))
    attempt("vm_limit_not_above_allocated", "Limit above the allocation",
            lambda: MicroVM.objects.create(host=host, vm_id="vm-y", workload="web", allocated_mib=512, current_limit_mib=900))
    attempt("MicroVM.clean()", "Form-level check: floor above the allocation",
            lambda: MicroVM(host=host, vm_id="vm-z", workload="web", allocated_mib=512, min_mib=1024).full_clean())
    attempt("unique_host_sample_tick", "Record the same host tick twice (a retried agent post)",
            lambda: HostSample.objects.create(host=host, tick=0, used_mib=1, committed_mib=1))
    attempt("unique_vm_sample_tick", "Record the same VM tick twice",
            lambda: VMSample.objects.create(vm=vm, tick=0, demand_mib=1, limit_mib=1, resident_mib=1))
    attempt("unique_policy_name_per_workspace", "Two policies named Balanced",
            lambda: Policy.objects.create(workspace=ws, name="Balanced"))
    attempt("policy_risk_range", "Risk budget of 50%",
            lambda: Policy.objects.create(workspace=ws, name="Reckless", risk_budget=0.5))
    attempt("policy_risk_range", "Risk budget entered as a percent (2 instead of 0.02)",
            lambda: Policy.objects.create(workspace=ws, name="Unit slip", risk_budget=2.0))
    attempt("policy_headroom_range", "Headroom of 80%",
            lambda: Policy.objects.create(workspace=ws, name="Too much headroom", headroom_pct=80))
    attempt("policy_step_range", "Reclaim step of 16 MiB",
            lambda: Policy.objects.create(workspace=ws, name="Tiny step", max_step_mib=16))
    attempt("policy_latency_budget_range", "Latency budget of 0%",
            lambda: Policy.objects.create(workspace=ws, name="No budget", latency_budget_pct=0))
    attempt("policy_min_vm_floor", "VM floor of 64 MiB",
            lambda: Policy.objects.create(workspace=ws, name="Low floor", min_vm_mib=64))
    attempt("Policy.clean()", "Scope a policy to another workspace's host",
            lambda: Policy(workspace=ws2, name="Cross", host=host).full_clean())
    attempt("benchmark_vm_count_range", "Benchmark with 500 VMs",
            lambda: BenchmarkRun.objects.create(workspace=ws, name="Huge", scenario="web_mix", vm_count=500))
    attempt("benchmark_duration_range", "Benchmark lasting 10 ticks",
            lambda: BenchmarkRun.objects.create(workspace=ws, name="Short", scenario="web_mix", duration_ticks=10))
    attempt("unique_result_per_strategy", "Two static results in one run",
            lambda: BenchmarkResult.objects.create(**result_kwargs))

    # Delete behaviour.
    attempt("Workspace.owner PROTECT", "Delete a user who owns a workspace", lambda: owner.delete())

    decision = ControllerDecision.objects.create(vm=vm, policy=policy, tick=1, action="inflate", delta_mib=-256,
                                                 new_limit_mib=3840, reason="test")
    alert = Alert.objects.create(host=host, vm=vm, severity="warning", kind="squeeze", message="test")

    def delete_policy_keeps_decision():
        policy.delete()
        decision.refresh_from_db()
        if decision.policy_id is not None:
            raise AssertionError("decision.policy was not cleared")
    attempt("ControllerDecision.policy SET_NULL", "Delete a policy; its decisions stay with policy cleared",
            delete_policy_keeps_decision, expect="accepted")

    def delete_vm_keeps_alert():
        vm_count = VMSample.objects.filter(vm=vm).count()
        vm.delete()
        alert.refresh_from_db()
        if alert.vm_id is not None or VMSample.objects.filter(vm_id=vm.pk).exists() or vm_count == 0:
            raise AssertionError("unexpected delete behaviour")
    attempt("Alert.vm SET_NULL, VMSample CASCADE", "Delete a VM; alerts stay, its samples go",
            delete_vm_keeps_alert, expect="accepted")

    def delete_host_cascades():
        host_id = host.pk
        host.delete()
        if HostSample.objects.filter(host_id=host_id).exists() or Alert.objects.filter(host_id=host_id).exists():
            raise AssertionError("host children survived")
    attempt("Host CASCADE", "Delete a host; its samples and alerts go with it", delete_host_cascades, expect="accepted")


def write_report():
    passed = sum(1 for row in ROWS if row[5])
    lines = [
        "# Constraint validation log",
        "",
        "Generated by `python docs/data_model/validate_constraints.py` against a throwaway test",
        "database. Each row tries to break one rule and records what the database did.",
        "",
        f"**{passed} of {len(ROWS)} behaved as designed.**",
        "",
        "| Constraint or rule | Attempt | Expected | Result | Detail |",
        "|---|---|---|---|---|",
    ]
    for constraint, description, expect, outcome, detail, ok in ROWS:
        mark = outcome if ok else f"{outcome} (UNEXPECTED)"
        lines.append(f"| `{constraint}` | {description} | {expect} | {mark} | {detail.replace('|', '/')} |")
    (HERE / "constraint_validation.md").write_text("\n".join(lines) + "\n")
    print(f"{passed}/{len(ROWS)} as designed; wrote {HERE / 'constraint_validation.md'}")
    return passed == len(ROWS)


def main():
    setup_test_environment()
    runner = DiscoverRunner(verbosity=0)
    old_config = runner.setup_databases()
    try:
        run()
        ok = write_report()
    finally:
        runner.teardown_databases(old_config)
        teardown_test_environment()
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
