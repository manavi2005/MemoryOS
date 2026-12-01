"""Policy services other apps call: which policy is in force, activation, and the default policy."""

import logging

from django.db import transaction
from django.db.models import F

from fleet.models import Alert

from .models import Certification, Policy

logger = logging.getLogger(__name__)

DEFAULT_POLICY_NAME = "Balanced default"


class ActivationError(Exception):
    """A policy cannot be activated; the message is a plain reason for the operator."""


def fresh_passing_certification(policy, host):
    """
    The newest certification for (policy, host) made after the policy's last
    edit, if it passed; else None. A newer failing run on the host withdraws an
    earlier pass.
    """
    latest = (
        Certification.objects.filter(policy=policy, host=host, created_at__gt=policy.updated_at)
        .order_by("-created_at", "-pk")
        .first()
    )
    return latest if latest is not None and latest.passed else None


def active_policy_for(host):
    """
    The policy in force on `host`, or None for static allocation.

    A host-scoped active policy wins. A workspace-wide active policy is in
    force only on hosts where its latest policy CI run since its last edit
    passed: activating it on one host never puts it on a host where it failed
    or never ran.
    """
    if host is None or host.pk is None:
        return None
    return active_policies_by_host(host.workspace_id, [host])[host.pk]


def active_policies_by_host(workspace, hosts):
    """{host.pk: policy in force or None} for many hosts of one workspace, in a fixed number of queries."""
    hosts = list(hosts)
    workspace_id = getattr(workspace, "pk", workspace)
    active = list(
        Policy.objects.filter(workspace_id=workspace_id, status=Policy.Status.ACTIVE).order_by("-updated_at", "-pk")
    )
    scoped = {}
    for policy in active:
        if policy.host_id is not None:
            scoped.setdefault(policy.host_id, policy)
    wide = [policy for policy in active if policy.host_id is None]
    passed = {}
    if wide and hosts:
        rows = (
            Certification.objects.filter(
                policy__in=wide, host__in=[h.pk for h in hosts], created_at__gt=F("policy__updated_at")
            )
            .order_by("-created_at", "-pk")
            .values_list("policy_id", "host_id", "passed")
        )
        for policy_id, host_id, ok in rows:
            passed.setdefault((policy_id, host_id), bool(ok))  # newest run per (policy, host) decides
    result = {}
    for host in hosts:
        policy = scoped.get(host.pk)
        if policy is None:
            policy = next((p for p in wide if passed.get((p.pk, host.pk))), None)
        result[host.pk] = policy
    return result


def activate_policy(policy, host, user=None):
    """Put `policy` in force for `host` (and its scope). Raises ActivationError with a plain reason."""
    policy.refresh_from_db()
    if host.workspace_id != policy.workspace_id:
        raise ActivationError("That host belongs to a different workspace.")
    if policy.host_id and policy.host_id != host.pk:
        raise ActivationError(f"This policy only applies to host {policy.host.name}.")
    if policy.status == Policy.Status.RETIRED:
        raise ActivationError("This policy is retired. Edit it to make a new draft, then certify it again.")
    cert = fresh_passing_certification(policy, host)
    if cert is None:
        raise ActivationError(
            f"{policy.name} has no passing certification on {host.name} since its last edit. "
            "Run policy CI on this host first."
        )
    with transaction.atomic():
        others = Policy.objects.filter(workspace_id=policy.workspace_id, status=Policy.Status.ACTIVE).exclude(
            pk=policy.pk
        )
        if policy.host_id:
            others = others.filter(host_id=policy.host_id)
        else:
            others = others.filter(host__isnull=True)
        retired = list(others.values_list("name", flat=True))
        others.update(status=Policy.Status.RETIRED)
        # QuerySet.update keeps updated_at, so the certification stays fresh.
        Policy.objects.filter(pk=policy.pk).update(status=Policy.Status.ACTIVE)
        in_force = active_policy_for(host)
        if in_force is not None and in_force.pk != policy.pk:
            message = (
                f"Policy {policy.name} is now active across the workspace, but {host.name} keeps its own "
                f"policy {in_force.name}, which takes precedence there"
            )
        else:
            message = f"Policy {policy.name} is now active on {host.name}"
        if retired:
            message += f"; it replaces {', '.join(retired)}"
        Alert.objects.create(
            host=host,
            severity=Alert.Severity.INFO,
            kind=Alert.Kind.POLICY,
            message=(message + ".")[:300],
            tick=host.sim_tick,
        )
    policy.status = Policy.Status.ACTIVE
    return policy


def adopt_default_policy(workspace, user, hosts):
    """Create (or reuse) the workspace-wide "Balanced default", certify it per host, activate where it passes."""
    from .certification import CertificationError, certify_policy

    policy, _ = Policy.objects.get_or_create(
        workspace=workspace,
        name=DEFAULT_POLICY_NAME,
        defaults={
            "risk_budget": 0.02,
            "headroom_pct": 10.0,
            "max_step_mib": 128,
            "compiled_by": "form",
            "created_by": user,
        },
    )
    for host in hosts:
        try:
            cert = certify_policy(policy, host, user=user)
            if cert.passed:
                activate_policy(policy, host, user=user)
            else:
                logger.info("Default policy failed certification on %s: %s", host.name, cert.reasons)
        except (CertificationError, ActivationError) as exc:
            logger.warning("Default policy not activated on host %s: %s", host.pk, exc)
        except Exception:  # one bad host must not stop the others
            logger.exception("Could not certify or activate the default policy on host %s", host.pk)
    policy.refresh_from_db()
    return policy
