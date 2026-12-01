from django.contrib.auth import get_user_model
from django.test import RequestFactory
from django.urls import reverse

from accounts.models import Membership
from accounts.workspace import SESSION_KEY, ensure_personal_workspace
from engine.workloads import make_fleet
from fleet.models import Host, MicroVM
from policies.models import Certification, Policy

User = get_user_model()


def make_user(username):
    user = User.objects.create_user(username=username, password="test-pass-123")
    workspace = ensure_personal_workspace(user).workspace
    return user, workspace


def make_host(workspace, name="fc-t1", n_vms=4, seed=3, scenario="web_mix"):
    specs = make_fleet(scenario, n_vms, seed)
    total = sum(s.allocated_mib for s in specs)
    host = Host.objects.create(
        workspace=workspace,
        name=name,
        total_memory_mib=int(total * 0.9) + 2048,
        reserved_memory_mib=2048,
        scenario=scenario,
        sim_seed=seed,
    )
    for i, spec in enumerate(specs):
        MicroVM.objects.create(
            host=host,
            vm_id=spec.vm_id,
            workload=spec.family,
            allocated_mib=spec.allocated_mib,
            min_mib=spec.min_mib,
            latency_critical=spec.latency_critical,
            sim_index=i,
        )
    return host


def make_policy(workspace, name="Test policy", **kwargs):
    return Policy.objects.create(workspace=workspace, name=name, **kwargs)


def fake_certification(policy, host, passed=True):
    """A certification row without running the twin (fast)."""
    return Certification.objects.create(
        policy=policy,
        host=host,
        passed=passed,
        replay_ticks=120,
        reclaimed_mib=2048.0,
        baseline_reclaimed_mib=0.0,
        oom_kills=0 if passed else 2,
        squeeze_rate=0.001,
        p99_inflation_pct=1.0,
        miss_rate=0.01,
        report={
            "passed": passed,
            "reasons": [] if passed else ["2 OOM kills across all scenarios."],
            "gates": [
                {"name": "no_oom_kills", "passed": passed, "detail": "OOM detail.", "required": True},
                {"name": "reclaim_vs_baseline", "passed": True, "detail": "Reclaim detail.", "required": False},
            ],
            "scenarios": {
                "recorded": {
                    "candidate": {
                        "mean_reclaimed_mib": 2048.0,
                        "squeeze_rate": 0.001,
                        "p99_inflation_pct": 1.0,
                        "oom_kills": 0,
                        "forecast_miss_rate": 0.01,
                    },
                    "baseline": {"mean_reclaimed_mib": 0.0},
                }
            },
            "timeseries": {
                "recorded": {
                    "candidate": {"tick": [0, 6, 12], "reclaimed_mib": [0.0, 1024.0, 2048.0]},
                    "baseline": {"tick": [0, 6, 12], "reclaimed_mib": [0.0, 0.0, 0.0]},
                }
            },
            "baseline_label": "Static allocation",
        },
        reasons=[] if passed else ["2 OOM kills across all scenarios."],
    )


def make_viewer(client, owner_workspace, username="viewer"):
    user = User.objects.create_user(username=username, password="test-pass-123")
    Membership.objects.create(user=user, workspace=owner_workspace, role=Membership.Role.VIEWER)
    client.force_login(user)
    response = client.post(reverse("accounts:switch_workspace"), {"workspace_id": owner_workspace.pk})
    assert response.status_code == 302 and client.session[SESSION_KEY] == owner_workspace.pk
    return user


__all__ = ["RequestFactory"]
