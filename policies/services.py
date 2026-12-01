"""Policy services other apps call: which policy is in force, activation, and the default policy."""

import logging

from django.db import transaction

from fleet.models import Alert

from .models import Certification, Policy

logger = logging.getLogger(__name__)

DEFAULT_POLICY_NAME = "Balanced default"


class ActivationError(Exception):
    """A policy cannot be activated; the message is a plain reason for the operator."""


def active_policy_for(host):
    """The policy in force on `host`: host-scoped first, then workspace-wide, else None."""
    if host is None:
        return None
    scoped = Policy.objects.filter(workspace_id=host.workspace_id, host=host, status=Policy.Status.ACTIVE).first()
    if scoped is not None:
        return scoped
    return Policy.objects.filter(
        workspace_id=host.workspace_id, host__isnull=True, status=Policy.Status.ACTIVE
    ).first()


def fresh_passing_certification(policy, host):
    """The newest passing certification for (policy, host) made after the policy's last edit, or None."""
    return (
        Certification.objects.filter(
            policy=policy, host=host, passed=True, created_at__gt=policy.updated_at
        )
        .order_by("-created_at")
        .first()
    )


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
