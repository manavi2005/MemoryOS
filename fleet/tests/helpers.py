from django.contrib.auth import get_user_model
from django.test import RequestFactory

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


def make_viewer(client, workspace, username="viewer"):
    user, _own = make_user(username)
    Membership.objects.create(user=user, workspace=workspace, role=Membership.Role.VIEWER)
    client.force_login(user)
    session = client.session
    session[SESSION_KEY] = workspace.pk
    session.save()
    return user


def make_active_policy(workspace, host=None, user=None, **kwargs):
    from policies.models import Policy

    return Policy.objects.create(
        workspace=workspace, name=kwargs.pop("name", "Test policy"), host=host,
        status=Policy.Status.ACTIVE, created_by=user, **kwargs
    )
