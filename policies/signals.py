"""Keep policy scope honest when a host goes away."""

import logging

from django.db.models.signals import pre_delete
from django.dispatch import receiver

from fleet.models import Host

from .models import Policy

logger = logging.getLogger(__name__)


@receiver(pre_delete, sender=Host, dispatch_uid="policies.retire_host_policies")
def retire_policies_of_deleted_host(sender, instance, **kwargs):
    """
    Retire every policy scoped to a host that is being deleted.

    Policy.host is SET_NULL so the policy survives as history, but a policy
    with no host means "every host in the workspace". Without this, an active
    host-scoped policy would silently start controlling hosts it was never
    certified on.
    """
    scoped = Policy.objects.filter(host=instance).exclude(status=Policy.Status.RETIRED)
    names = list(scoped.values_list("name", flat=True))
    if names:
        scoped.update(status=Policy.Status.RETIRED)
        logger.info("Host %s deleted; retired its host-scoped policies: %s", instance.pk, ", ".join(names))
