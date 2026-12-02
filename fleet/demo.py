"""Build a seeded demo fleet of digital-twin hosts so a new workspace has something to look at."""

import logging
import math

from django.db import transaction

from engine.workloads import make_fleet

from .models import Host, MicroVM
from .twin_service import advance_host

logger = logging.getLogger(__name__)

DEMO_HOSTS = [
    {"name": "fc-a1", "scenario": "ai_sandboxes", "vm_count": 32, "seed": 11},
    {"name": "fc-a2", "scenario": "web_mix", "vm_count": 24, "seed": 12},
    {"name": "fc-b1", "scenario": "batch_heavy", "vm_count": 20, "seed": 13},
]
DEMO_HOST_NAMES = [row["name"] for row in DEMO_HOSTS]
HOST_RESERVED_MIB = 2048
STATIC_WARMUP_TICKS = 180
POLICY_TICKS = 360


def size_host_mib(specs, reserved_mib=HOST_RESERVED_MIB):
    """Total memory (a multiple of 16 GiB) so static allocation fits with 10% slack plus the host reserve."""
    allocated = sum(int(s.allocated_mib) for s in specs)
    return int(math.ceil((allocated * 1.10 + reserved_mib) / 16384.0) * 16384)


def create_twin_host(workspace, name, scenario, vm_count, seed, total_memory_mib=None):
    """Create one digital-twin host and its microVMs from the engine's seeded fleet generator."""
    specs = make_fleet(scenario, int(vm_count), int(seed))
    total = int(total_memory_mib) if total_memory_mib else size_host_mib(specs)
    with transaction.atomic():
        host = Host.objects.create(
            workspace=workspace,
            name=name,
            total_memory_mib=total,
            reserved_memory_mib=HOST_RESERVED_MIB,
            source=Host.Source.SIMULATED,
            platform=Host.Platform.SIMULATED,
            scenario=scenario,
            sim_seed=int(seed),
        )
        MicroVM.objects.bulk_create(
            [
                MicroVM(
                    host=host,
                    vm_id=spec.vm_id,
                    workload=spec.family,
                    allocated_mib=int(spec.allocated_mib),
                    min_mib=int(min(spec.min_mib, spec.allocated_mib)),
                    current_limit_mib=int(spec.allocated_mib),
                    latency_critical=bool(spec.latency_critical),
                    sim_index=i,
                )
                for i, spec in enumerate(specs)
            ]
        )
    return host


def create_demo_fleet(workspace, user, warmup_ticks=STATIC_WARMUP_TICKS, policy_ticks=POLICY_TICKS):
    """Create the three demo hosts whose names are free, run them static, adopt a policy, run on."""
    taken = set(Host.objects.filter(workspace=workspace).values_list("name", flat=True))
    hosts = []
    for row in DEMO_HOSTS:
        if row["name"] in taken:
            continue
        hosts.append(create_twin_host(workspace, row["name"], row["scenario"], row["vm_count"], row["seed"]))
    if not hosts:
        return []

    for host in hosts:
        if warmup_ticks:
            advance_host(host, warmup_ticks, user=user)

    try:
        from policies.services import adopt_default_policy

        adopt_default_policy(workspace, user, hosts)
    except ImportError:
        logger.warning("policies.services.adopt_default_policy is not available; demo hosts stay on static allocation.")
    except Exception:  # noqa: BLE001 - the demo still works with static allocation
        logger.exception("Could not adopt the default policy for the demo fleet.")

    for host in hosts:
        host.refresh_from_db()
        if policy_ticks:
            advance_host(host, policy_ticks, user=user)
    return hosts
