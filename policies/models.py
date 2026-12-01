from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q
from django.urls import reverse


class Policy(models.Model):
    """
    How aggressively MemoryOS may reclaim memory, expressed as a risk budget
    instead of raw knobs. A policy must pass certification on a host's own
    recorded history before it can be activated there.
    """

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        CERTIFIED = "certified", "Certified"
        REJECTED = "rejected", "Failed certification"
        ACTIVE = "active", "Active"
        RETIRED = "retired", "Retired"

    workspace = models.ForeignKey(
        "accounts.Workspace", on_delete=models.CASCADE, related_name="policies"
    )
    name = models.CharField(max_length=80)
    host = models.ForeignKey(
        "fleet.Host",
        on_delete=models.SET_NULL,  # a policy outlives a decommissioned host as history
        null=True,
        blank=True,
        related_name="policies",
        help_text="Leave empty to target every host in the workspace.",
    )
    risk_budget = models.FloatField(
        default=0.02,
        validators=[MinValueValidator(0.001), MaxValueValidator(0.2)],
        help_text="Allowed fraction of intervals where a VM's demand may exceed its forecast bound.",
    )
    headroom_pct = models.FloatField(
        default=10.0, validators=[MinValueValidator(0), MaxValueValidator(50)]
    )
    min_vm_mib = models.PositiveIntegerField(default=256, validators=[MinValueValidator(128)])
    max_step_mib = models.PositiveIntegerField(
        default=128, validators=[MinValueValidator(64), MaxValueValidator(8192)]
    )
    latency_budget_pct = models.FloatField(
        default=5.0,
        validators=[MinValueValidator(0.5), MaxValueValidator(50)],
        help_text="Allowed increase in p99 latency versus static allocation.",
    )
    protect_latency_critical = models.BooleanField(default=True)
    adaptive_enabled = models.BooleanField(default=True)
    source_text = models.TextField(blank=True, help_text="Plain-English intent, if compiled.")
    compiled_by = models.CharField(max_length=64, blank=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.DRAFT)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at"]
        verbose_name_plural = "policies"
        constraints = [
            models.UniqueConstraint(fields=["workspace", "name"], name="unique_policy_name_per_workspace"),
            models.CheckConstraint(
                condition=Q(risk_budget__gte=0.001) & Q(risk_budget__lte=0.2), name="policy_risk_range"
            ),
            models.CheckConstraint(
                condition=Q(headroom_pct__gte=0) & Q(headroom_pct__lte=50), name="policy_headroom_range"
            ),
            models.CheckConstraint(
                condition=Q(max_step_mib__gte=64) & Q(max_step_mib__lte=8192), name="policy_step_range"
            ),
            models.CheckConstraint(
                condition=Q(latency_budget_pct__gte=0.5) & Q(latency_budget_pct__lte=50),
                name="policy_latency_budget_range",
            ),
            models.CheckConstraint(condition=Q(min_vm_mib__gte=128), name="policy_min_vm_floor"),
        ]

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        return reverse("policies:detail", args=[self.pk])

    def clean(self):
        if self.host_id and self.workspace_id and self.host.workspace_id != self.workspace_id:
            raise ValidationError({"host": "That host belongs to a different workspace."})

    def to_engine_params(self):
        """Parameters for engine.strategies.MemoryOSStrategy."""
        return {
            "risk_budget": self.risk_budget,
            "headroom_pct": self.headroom_pct,
            "min_vm_mib": self.min_vm_mib,
            "max_step_mib": self.max_step_mib,
            "protect_latency_critical": self.protect_latency_critical,
            "adaptive": self.adaptive_enabled,
        }


class Certification(models.Model):
    """
    The result of replaying a host's recorded telemetry, plus stress scenarios,
    through the digital twin under a candidate policy. Activation requires a
    passing certification newer than the policy's last edit.
    """

    policy = models.ForeignKey(Policy, on_delete=models.CASCADE, related_name="certifications")
    host = models.ForeignKey("fleet.Host", on_delete=models.CASCADE, related_name="certifications")
    created_at = models.DateTimeField(auto_now_add=True)
    passed = models.BooleanField()
    replay_ticks = models.PositiveIntegerField()
    reclaimed_mib = models.FloatField(help_text="Mean memory reclaimed by the candidate policy.")
    baseline_reclaimed_mib = models.FloatField(help_text="Mean reclaimed by the current setup.")
    oom_kills = models.PositiveIntegerField()
    squeeze_rate = models.FloatField()
    p99_inflation_pct = models.FloatField()
    miss_rate = models.FloatField(null=True, blank=True)
    report = models.JSONField(default=dict, blank=True)
    reasons = models.JSONField(default=list, blank=True)
    ai_summary = models.JSONField(
        default=dict, blank=True, help_text="Latest explanation: text, route, verified, model."
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        verdict = "passed" if self.passed else "failed"
        return f"{self.policy.name} on {self.host.name}: {verdict}"

    def get_absolute_url(self):
        return reverse("policies:detail", args=[self.policy_id]) + f"#certification-{self.pk}"
