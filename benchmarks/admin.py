from django.contrib import admin

from .models import BenchmarkResult, BenchmarkRun


class BenchmarkResultInline(admin.TabularInline):
    model = BenchmarkResult
    extra = 0
    exclude = ["timeseries"]


@admin.register(BenchmarkRun)
class BenchmarkRunAdmin(admin.ModelAdmin):
    list_display = ["name", "workspace", "scenario", "vm_count", "duration_ticks", "seed", "status", "runtime_ms", "created_at"]
    list_filter = ["scenario", "status", "workspace"]
    search_fields = ["name"]
    inlines = [BenchmarkResultInline]


@admin.register(BenchmarkResult)
class BenchmarkResultAdmin(admin.ModelAdmin):
    list_display = ["run", "strategy", "density_gain_pct", "p99_inflation_pct", "oom_kills", "squeeze_rate", "slo_met"]
    list_filter = ["strategy", "slo_met"]
    exclude = ["timeseries"]
