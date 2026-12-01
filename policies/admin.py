from django.contrib import admin

from .models import Certification, Policy


class CertificationInline(admin.TabularInline):
    model = Certification
    extra = 0
    fields = ["host", "passed", "reclaimed_mib", "oom_kills", "squeeze_rate", "p99_inflation_pct", "created_at"]
    readonly_fields = fields


@admin.register(Policy)
class PolicyAdmin(admin.ModelAdmin):
    list_display = ["name", "workspace", "host", "status", "risk_budget", "headroom_pct", "compiled_by", "updated_at"]
    list_filter = ["status", "compiled_by", "workspace"]
    search_fields = ["name", "source_text"]
    inlines = [CertificationInline]


@admin.register(Certification)
class CertificationAdmin(admin.ModelAdmin):
    list_display = ["policy", "host", "passed", "reclaimed_mib", "oom_kills", "squeeze_rate", "p99_inflation_pct", "created_at"]
    list_filter = ["passed"]
