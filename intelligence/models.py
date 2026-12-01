from django.conf import settings
from django.db import models


class AIInteraction(models.Model):
    """
    Audit and cost log for every language-feature request: which route served
    it (rules, model, template, fallback, cache), what it cost, and whether its
    output passed verification. Doubles as the explanation cache.
    """

    class Feature(models.TextChoices):
        POLICY_COMPILER = "policy_compiler", "Policy compiler"
        EXPLAINER = "explainer", "Explanation"

    class Route(models.TextChoices):
        RULES = "rules", "Rule parser"
        LLM = "llm", "Language model"
        TEMPLATE = "template", "Template"
        FALLBACK = "fallback", "Model failed, used fallback"
        CACHED = "cached", "Served from cache"

    workspace = models.ForeignKey(
        "accounts.Workspace",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="ai_interactions",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    feature = models.CharField(max_length=32, choices=Feature.choices)
    route = models.CharField(max_length=16, choices=Route.choices)
    model_name = models.CharField(max_length=64, blank=True)
    input_digest = models.CharField(max_length=64, db_index=True)
    input_text = models.TextField(blank=True)
    output_text = models.TextField(blank=True)
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    latency_ms = models.PositiveIntegerField(default=0)
    verified = models.BooleanField(null=True, blank=True)
    error = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["feature", "input_digest"], name="ai_cache_lookup")]

    def __str__(self):
        return f"{self.feature} via {self.route} at {self.created_at:%Y-%m-%d %H:%M}"
