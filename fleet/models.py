import hashlib
import hmac
import secrets

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import F, Q
from django.urls import reverse
from django.utils import timezone

from engine.catalog import SCENARIOS, WORKLOAD_FAMILIES, choices

# An agent VM missing from this many consecutive reports counts as stopped: it is
# left out of host totals, policy CI and the risk dial until it reports again.
STALE_VM_TICKS = 30


def reporting_vm_q(prefix=""):
    """
    Q for VMs that count as present. `prefix` is the path from the queried model
    to MicroVM ("" on MicroVM itself, "vms__" on Host).

    Digital-twin VMs (no last_seen_tick) always count. An agent VM counts while
    it reported within STALE_VM_TICKS ticks of its host's latest report.
    """
    host_tick = F("sim_tick") if prefix == "vms__" else F(f"{prefix}host__sim_tick")
    return Q(**{f"{prefix}last_seen_tick__isnull": True}) | Q(
        **{f"{prefix}last_seen_tick__gte": host_tick - (STALE_VM_TICKS + 1)}
    )


class Host(models.Model):
    """
    A physical Linux/KVM server running Firecracker microVMs.

    A host is either a digital twin (simulated from a seeded workload scenario,
    stepped forward on demand) or a real server whose agent posts telemetry.
    """

    class Source(models.TextChoices):
        SIMULATED = "simulated", "Digital twin"
        AGENT = "agent", "Host agent"

    class Platform(models.TextChoices):
        FIRECRACKER = "firecracker", "Firecracker microVMs"
        CONTAINERS = "containers", "Containers (cgroup v2)"
        SIMULATED = "simulated", "Simulated"

    workspace = models.ForeignKey(
        "accounts.Workspace", on_delete=models.CASCADE, related_name="hosts"
    )
    name = models.CharField(max_length=64)
    total_memory_mib = models.PositiveIntegerField()
    reserved_memory_mib = models.PositiveIntegerField(
        default=2048, help_text="Memory kept for the host OS and the VMM."
    )
    cpu_count = models.PositiveSmallIntegerField(default=32)
    source = models.CharField(max_length=16, choices=Source.choices, default=Source.SIMULATED)
    platform = models.CharField(
        max_length=16,
        choices=Platform.choices,
        default=Platform.FIRECRACKER,
        help_text="What the host runs. An agent that reports host.platform sets it on every report.",
    )
    scenario = models.CharField(max_length=32, choices=choices(SCENARIOS), blank=True)
    sim_seed = models.PositiveIntegerField(default=0)
    sim_tick = models.PositiveIntegerField(
        default=0, help_text="Next tick the digital twin will simulate."
    )
    controller_state = models.JSONField(default=dict, blank=True)
    last_seen_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["workspace", "name"], name="unique_host_name_per_workspace"),
            models.CheckConstraint(
                condition=Q(reserved_memory_mib__lt=F("total_memory_mib")),
                name="host_reserved_below_total",
            ),
        ]

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        return reverse("fleet:host_detail", args=[self.pk])

    @property
    def usable_memory_mib(self):
        return self.total_memory_mib - self.reserved_memory_mib


class MicroVM(models.Model):
    """
    One Firecracker microVM on a host. `current_limit_mib` is the memory the
    guest may use right now: its allocation minus what the balloon has reclaimed.
    """

    host = models.ForeignKey(Host, on_delete=models.CASCADE, related_name="vms")
    vm_id = models.CharField(max_length=64)
    workload = models.CharField(max_length=32, choices=choices(WORKLOAD_FAMILIES))
    allocated_mib = models.PositiveIntegerField()
    min_mib = models.PositiveIntegerField(default=256)
    current_limit_mib = models.PositiveIntegerField(default=0)
    latency_critical = models.BooleanField(
        default=False, help_text="Latency-critical VMs are never squeezed by reclaim."
    )
    sim_index = models.PositiveIntegerField(
        default=0, help_text="Column of this VM in the digital twin's demand matrix."
    )
    last_seen_tick = models.PositiveIntegerField(
        null=True, blank=True, help_text="Last tick a host agent reported this VM. Empty for digital-twin VMs."
    )
    instance_id = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="Identity of the running guest as the agent reports it (for Firecracker, pid and start time). "
        "A new value means the guest rebooted under the same name.",
    )
    history_start_tick = models.PositiveIntegerField(
        default=0, help_text="The controller ignores this VM's telemetry before this tick (set when the guest reboots)."
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["host__name", "vm_id"]
        constraints = [
            models.UniqueConstraint(fields=["host", "vm_id"], name="unique_vm_id_per_host"),
            models.CheckConstraint(
                condition=Q(min_mib__lte=F("allocated_mib")), name="vm_min_not_above_allocated"
            ),
            models.CheckConstraint(
                condition=Q(current_limit_mib__lte=F("allocated_mib")),
                name="vm_limit_not_above_allocated",
            ),
        ]

    def __str__(self):
        return f"{self.vm_id} on {self.host.name}"

    def get_absolute_url(self):
        return reverse("fleet:vm_detail", args=[self.pk])

    def clean(self):
        if self.allocated_mib and self.min_mib > self.allocated_mib:
            raise ValidationError({"min_mib": "Minimum memory cannot exceed the allocation."})
        if self.current_limit_mib and self.current_limit_mib > self.allocated_mib:
            raise ValidationError({"current_limit_mib": "The limit cannot exceed the allocation."})

    def save(self, *args, **kwargs):
        if not self.current_limit_mib:
            self.current_limit_mib = self.allocated_mib
        super().save(*args, **kwargs)

    @property
    def reclaimed_mib(self):
        return self.allocated_mib - self.current_limit_mib


class AgentKey(models.Model):
    """
    A credential a host agent uses to post telemetry. Only a SHA-256 hash is
    stored; the raw key is shown once when issued.
    """

    host = models.ForeignKey(Host, on_delete=models.CASCADE, related_name="agent_keys")
    name = models.CharField(max_length=64, default="agent")
    prefix = models.CharField(max_length=16, unique=True)
    key_hash = models.CharField(max_length=64)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    revoked = models.BooleanField(default=False)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.prefix}… ({self.host.name})"

    @staticmethod
    def _hash(raw_key):
        return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()

    @classmethod
    def issue(cls, host, user=None, name="agent"):
        """Create a key and return (AgentKey, raw_key). The raw key is never stored."""
        raw_key = "mos_" + secrets.token_urlsafe(32)
        key = cls.objects.create(
            host=host, name=name, prefix=raw_key[:12], key_hash=cls._hash(raw_key), created_by=user
        )
        return key, raw_key

    @classmethod
    def authenticate(cls, raw_key):
        """Return the active key matching `raw_key`, or None."""
        if not raw_key or not raw_key.startswith("mos_"):
            return None
        key = cls.objects.filter(prefix=raw_key[:12], revoked=False).select_related("host").first()
        if key is None or not hmac.compare_digest(key.key_hash, cls._hash(raw_key)):
            return None
        key.last_used_at = timezone.now()
        key.save(update_fields=["last_used_at"])
        return key


class HostSample(models.Model):
    """Host-level telemetry for one control tick (10 seconds)."""

    host = models.ForeignKey(Host, on_delete=models.CASCADE, related_name="samples")
    tick = models.PositiveIntegerField()
    recorded_at = models.DateTimeField(default=timezone.now)
    used_mib = models.PositiveIntegerField(help_text="Physical memory resident across all VMs.")
    committed_mib = models.PositiveIntegerField(help_text="Sum of VM limits the host has promised.")
    reclaimed_mib = models.PositiveIntegerField(default=0)
    psi_some_avg10 = models.FloatField(default=0.0, help_text="Linux memory pressure, 0-100.")
    squeezed_vms = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["host", "tick"]
        constraints = [
            models.UniqueConstraint(fields=["host", "tick"], name="unique_host_sample_tick"),
        ]
        indexes = [models.Index(fields=["host", "-tick"], name="hostsample_recent")]

    def __str__(self):
        return f"{self.host.name} @ tick {self.tick}"


class VMSample(models.Model):
    """VM-level telemetry for one control tick."""

    vm = models.ForeignKey(MicroVM, on_delete=models.CASCADE, related_name="samples")
    tick = models.PositiveIntegerField()
    recorded_at = models.DateTimeField(default=timezone.now)
    demand_mib = models.PositiveIntegerField(help_text="Estimated working set.")
    limit_mib = models.PositiveIntegerField()
    resident_mib = models.PositiveIntegerField()
    forecast_upper_mib = models.PositiveIntegerField(null=True, blank=True)
    backed_mib = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Host memory backing this VM as the hypervisor reports it (Firecracker process RSS). "
        "Empty when unknown, and always for digital-twin VMs.",
    )
    available_mib = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Memory the guest kernel reports as available (MemAvailable, from Firecracker balloon statistics). "
        "Empty when unknown, and always for digital-twin VMs.",
    )
    squeezed = models.BooleanField(default=False)
    latency_ms = models.FloatField(default=0.0)

    class Meta:
        ordering = ["vm", "tick"]
        constraints = [
            models.UniqueConstraint(fields=["vm", "tick"], name="unique_vm_sample_tick"),
        ]
        indexes = [models.Index(fields=["vm", "-tick"], name="vmsample_recent")]

    def __str__(self):
        return f"{self.vm.vm_id} @ tick {self.tick}"


class ControllerDecision(models.Model):
    """
    One action the controller took on a VM, with the signal that caused it.
    This log is what makes the controller explainable and auditable.
    """

    class Action(models.TextChoices):
        INFLATE = "inflate", "Reclaim memory (inflate balloon)"
        DEFLATE = "deflate", "Return memory (deflate balloon)"
        HOLD = "hold", "Hold"
        BACKOFF = "backoff", "Back off after pressure"

    vm = models.ForeignKey(MicroVM, on_delete=models.CASCADE, related_name="decisions")
    policy = models.ForeignKey(
        "policies.Policy",
        on_delete=models.SET_NULL,  # keep the audit trail when a policy is deleted
        null=True,
        blank=True,
        related_name="decisions",
    )
    tick = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)
    action = models.CharField(max_length=16, choices=Action.choices)
    delta_mib = models.IntegerField(help_text="New limit minus old limit; negative means reclaimed.")
    new_limit_mib = models.PositiveIntegerField()
    forecast_upper_mib = models.PositiveIntegerField(null=True, blank=True)
    risk_level = models.FloatField(null=True, blank=True, help_text="Adaptive miss-rate target used.")
    reason = models.CharField(max_length=240)

    class Meta:
        ordering = ["-tick", "-id"]
        indexes = [models.Index(fields=["vm", "-tick"], name="decision_recent")]

    def __str__(self):
        return f"{self.action} {self.delta_mib:+d} MiB on {self.vm.vm_id} @ {self.tick}"


class Alert(models.Model):
    """A safety event an operator should know about."""

    class Severity(models.TextChoices):
        INFO = "info", "Info"
        WARNING = "warning", "Warning"
        CRITICAL = "critical", "Critical"

    class Kind(models.TextChoices):
        SQUEEZE = "squeeze", "VM squeezed below its working set"
        OOM = "oom", "Out-of-memory kill"
        EMERGENCY_DEFLATE = "emergency_deflate", "Guest pulled memory back to avoid an OOM kill"
        HOST_PRESSURE = "host_pressure", "Host memory pressure"
        FORECAST_MISS = "forecast_miss", "Forecast miss rate above budget"
        AGENT_STALE = "agent_stale", "Agent stopped reporting"
        POLICY = "policy", "Policy change"

    host = models.ForeignKey(Host, on_delete=models.CASCADE, related_name="alerts")
    vm = models.ForeignKey(
        MicroVM, on_delete=models.SET_NULL, null=True, blank=True, related_name="alerts"
    )
    severity = models.CharField(max_length=16, choices=Severity.choices)
    kind = models.CharField(max_length=32, choices=Kind.choices)
    message = models.CharField(max_length=300)
    tick = models.PositiveIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    resolved = models.BooleanField(default=False)

    class Meta:
        ordering = ["resolved", "-created_at"]
        indexes = [models.Index(fields=["host", "resolved"], name="alert_open_by_host")]

    def __str__(self):
        return f"[{self.severity}] {self.message}"
