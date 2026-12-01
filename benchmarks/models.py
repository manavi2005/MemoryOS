from django.conf import settings
from django.db import models
from django.db.models import Q
from django.urls import reverse

from engine.catalog import SCENARIOS, STRATEGIES, choices


class BenchmarkRun(models.Model):
    """
    A reproducible head-to-head: the same seeded workload replayed under every
    memory strategy, so results differ only by policy.
    """

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        RUNNING = "running", "Running"
        DONE = "done", "Done"
        FAILED = "failed", "Failed"

    workspace = models.ForeignKey(
        "accounts.Workspace", on_delete=models.CASCADE, related_name="benchmark_runs"
    )
    name = models.CharField(max_length=100)
    scenario = models.CharField(max_length=32, choices=choices(SCENARIOS))
    vm_count = models.PositiveSmallIntegerField(default=24)
    host_memory_gib = models.PositiveSmallIntegerField(default=128)
    duration_ticks = models.PositiveIntegerField(default=720, help_text="One tick is 10 seconds.")
    seed = models.PositiveIntegerField(default=7)
    risk_budget = models.FloatField(default=0.02)
    headroom_pct = models.FloatField(default=10.0)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    error = models.TextField(blank=True)
    runtime_ms = models.PositiveIntegerField(null=True, blank=True)
    ai_summary = models.JSONField(
        default=dict, blank=True, help_text="Latest explanation: text, route, verified, model."
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.CheckConstraint(
                condition=Q(vm_count__gte=4) & Q(vm_count__lte=80), name="benchmark_vm_count_range"
            ),
            models.CheckConstraint(
                condition=Q(duration_ticks__gte=60) & Q(duration_ticks__lte=2160),
                name="benchmark_duration_range",
            ),
            models.CheckConstraint(
                condition=Q(risk_budget__gte=0.001) & Q(risk_budget__lte=0.2),
                name="benchmark_risk_range",
            ),
        ]

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        return reverse("benchmarks:detail", args=[self.pk])

    @property
    def duration_minutes(self):
        return self.duration_ticks * 10 // 60


class BenchmarkResult(models.Model):
    """One strategy's outcome within a benchmark run."""

    run = models.ForeignKey(BenchmarkRun, on_delete=models.CASCADE, related_name="results")
    strategy = models.CharField(max_length=32, choices=choices(STRATEGIES))
    mean_reclaimed_mib = models.FloatField()
    peak_committed_mib = models.FloatField()
    effective_density = models.FloatField(help_text="VMs of this mix the host could hold.")
    density_gain_pct = models.FloatField(help_text="Versus static allocation.")
    p99_latency_ms = models.FloatField()
    p99_inflation_pct = models.FloatField()
    oom_kills = models.PositiveIntegerField()
    squeeze_rate = models.FloatField(help_text="Fraction of VM-intervals below working set.")
    host_overflow_ticks = models.PositiveIntegerField()
    emergency_deflates = models.PositiveIntegerField(
        default=0, help_text="Times a guest pulled memory back from the balloon to avoid an OOM."
    )
    forecast_miss_rate = models.FloatField(null=True, blank=True)
    slo_met = models.BooleanField()
    timeseries = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["run", "strategy"]
        constraints = [
            models.UniqueConstraint(fields=["run", "strategy"], name="unique_result_per_strategy"),
        ]

    def __str__(self):
        return f"{self.run.name}: {self.strategy}"
