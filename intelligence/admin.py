from django.contrib import admin

from .models import AIInteraction


@admin.register(AIInteraction)
class AIInteractionAdmin(admin.ModelAdmin):
    list_display = ["created_at", "feature", "route", "model_name", "input_tokens", "output_tokens", "latency_ms", "verified"]
    list_filter = ["feature", "route", "verified", "model_name"]
    search_fields = ["input_text", "output_text", "error"]
    readonly_fields = [f.name for f in AIInteraction._meta.fields]
