from django.contrib import admin

from .models import AgentKey, Alert, ControllerDecision, Host, HostSample, MicroVM, VMSample


class MicroVMInline(admin.TabularInline):
    model = MicroVM
    extra = 0
    fields = ["vm_id", "workload", "allocated_mib", "current_limit_mib", "latency_critical"]


@admin.register(Host)
class HostAdmin(admin.ModelAdmin):
    list_display = ["name", "workspace", "source", "scenario", "total_memory_mib", "sim_tick", "last_seen_at"]
    list_filter = ["source", "scenario", "workspace"]
    search_fields = ["name", "workspace__name"]
    inlines = [MicroVMInline]


@admin.register(MicroVM)
class MicroVMAdmin(admin.ModelAdmin):
    list_display = ["vm_id", "host", "workload", "allocated_mib", "current_limit_mib", "latency_critical"]
    list_filter = ["workload", "latency_critical", "host__workspace"]
    search_fields = ["vm_id", "host__name"]


@admin.register(AgentKey)
class AgentKeyAdmin(admin.ModelAdmin):
    list_display = ["prefix", "host", "name", "created_at", "last_used_at", "revoked"]
    list_filter = ["revoked"]
    readonly_fields = ["prefix", "key_hash"]


@admin.register(HostSample)
class HostSampleAdmin(admin.ModelAdmin):
    list_display = ["host", "tick", "used_mib", "committed_mib", "reclaimed_mib", "psi_some_avg10", "squeezed_vms"]
    list_filter = ["host"]


@admin.register(VMSample)
class VMSampleAdmin(admin.ModelAdmin):
    list_display = ["vm", "tick", "demand_mib", "limit_mib", "forecast_upper_mib", "squeezed", "latency_ms"]
    list_filter = ["squeezed", "vm__host"]


@admin.register(ControllerDecision)
class ControllerDecisionAdmin(admin.ModelAdmin):
    list_display = ["vm", "tick", "action", "delta_mib", "new_limit_mib", "risk_level", "policy"]
    list_filter = ["action", "vm__host"]
    search_fields = ["vm__vm_id", "reason"]


@admin.register(Alert)
class AlertAdmin(admin.ModelAdmin):
    list_display = ["created_at", "host", "vm", "severity", "kind", "resolved"]
    list_filter = ["severity", "kind", "resolved", "host"]
    search_fields = ["message"]
