from django.contrib.auth import get_user_model
from django.test import RequestFactory
from django.urls import reverse

from accounts.models import Membership
from accounts.workspace import SESSION_KEY, ensure_personal_workspace
from fleet.demo import create_twin_host

User = get_user_model()


def make_user(username, password="pw-test-12345"):
    user = User.objects.create_user(username=username, password=password)
    workspace = ensure_personal_workspace(user).workspace
    return user, workspace


def make_twin(workspace, name="tw-1", vms=4, seed=3, scenario="web_mix"):
    return create_twin_host(workspace, name, scenario, vms, seed)


def switch_workspace(client, workspace):
    """Switch the signed-in client to `workspace` through the real switch view, as a user would."""
    response = client.post(reverse("accounts:switch_workspace"), {"workspace_id": workspace.pk})
    assert response.status_code == 302, response.status_code
    assert client.session[SESSION_KEY] == workspace.pk
    return response


def make_viewer(client, workspace, username="viewer"):
    user, _own = make_user(username)
    Membership.objects.create(user=user, workspace=workspace, role=Membership.Role.VIEWER)
    client.force_login(user)
    switch_workspace(client, workspace)
    return user


def pass_certification(policy, host):
    """A passing certification row for (policy, host), without running the twin."""
    from policies.models import Certification

    return Certification.objects.create(
        policy=policy, host=host, passed=True, replay_ticks=60, reclaimed_mib=0.0, baseline_reclaimed_mib=0.0,
        oom_kills=0, squeeze_rate=0.0, p99_inflation_pct=0.0, report={}, reasons=[],
    )


def make_active_policy(workspace, host=None, user=None, **kwargs):
    """An active policy. A workspace-wide one gets a passing certification on every host that exists now."""
    from fleet.models import Host
    from policies.models import Policy

    policy = Policy.objects.create(
        workspace=workspace, name=kwargs.pop("name", "Test policy"), host=host,
        status=Policy.Status.ACTIVE, created_by=user, **kwargs
    )
    if host is None:
        for each in Host.objects.filter(workspace=workspace):
            pass_certification(policy, each)
    return policy
