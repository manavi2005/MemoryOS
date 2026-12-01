from django import forms
from django.conf import settings

from engine.catalog import SCENARIOS, choices
from engine.workloads import make_fleet

from .demo import HOST_RESERVED_MIB, size_host_mib
from .models import Alert, Host


class HostCreateForm(forms.Form):
    KIND_TWIN = "simulated"
    KIND_AGENT = "agent"
    KIND_CHOICES = [
        (KIND_TWIN, "Digital twin (simulated from a workload scenario)"),
        (KIND_AGENT, "Real host (runs the MemoryOS agent)"),
    ]

    name = forms.SlugField(
        max_length=64, help_text="Short host name, for example fc-c1. Letters, digits, '-' and '_'."
    )
    kind = forms.ChoiceField(choices=KIND_CHOICES, initial=KIND_TWIN, label="Host type")
    scenario = forms.ChoiceField(
        choices=choices(SCENARIOS), initial="mixed_fleet", required=False,
        help_text="Workload mix for a digital twin.",
    )
    vm_count = forms.IntegerField(
        min_value=4, max_value=60, initial=16, required=False, label="Number of microVMs",
        help_text="Digital twins only, 4 to 60.",
    )
    total_memory_gib = forms.IntegerField(
        min_value=4, max_value=4096, required=False, label="Total memory (GiB)",
        help_text="Leave blank for a digital twin to size it so static allocation fits.",
    )
    seed = forms.IntegerField(min_value=0, max_value=1_000_000, initial=42, required=False,
                              help_text="Same seed, same workloads. Digital twins only.")

    def __init__(self, *args, workspace=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.workspace = workspace

    def clean_name(self):
        name = self.cleaned_data["name"]
        if self.workspace is not None and Host.objects.filter(workspace=self.workspace, name=name).exists():
            raise forms.ValidationError("A host with this name already exists in this workspace.")
        return name

    def clean(self):
        data = super().clean()
        if self.workspace is not None:
            cap = int(getattr(settings, "MEMORYOS_MAX_HOSTS_PER_WORKSPACE", 50))
            if Host.objects.filter(workspace=self.workspace).count() >= cap:
                raise forms.ValidationError(f"This workspace already has the maximum of {cap} hosts.")
        kind = data.get("kind")
        total_gib = data.get("total_memory_gib")
        if kind == self.KIND_TWIN:
            if not data.get("scenario"):
                self.add_error("scenario", "Pick a workload scenario for the digital twin.")
            if data.get("vm_count") is None:
                self.add_error("vm_count", "Enter how many microVMs the twin should run (4 to 60).")
            if data.get("seed") is None:
                data["seed"] = 42
            if self.errors:
                return data
            specs = make_fleet(data["scenario"], data["vm_count"], data["seed"])
            data["specs"] = specs
            allocated = sum(s.allocated_mib for s in specs)
            if total_gib:
                total_mib = total_gib * 1024
                if total_mib - HOST_RESERVED_MIB < allocated:
                    needed = -(-(allocated + HOST_RESERVED_MIB) // 1024)
                    self.add_error(
                        "total_memory_gib",
                        f"Too small: these {len(specs)} VMs reserve {allocated / 1024:.1f} GiB, so the host "
                        f"needs at least {needed} GiB for static allocation to fit.",
                    )
                data["total_memory_mib"] = total_mib
            else:
                data["total_memory_mib"] = size_host_mib(specs)
        elif kind == self.KIND_AGENT:
            if not total_gib:
                self.add_error("total_memory_gib", "Enter the real host's total memory in GiB.")
            else:
                data["total_memory_mib"] = total_gib * 1024
                if data["total_memory_mib"] <= HOST_RESERVED_MIB:
                    self.add_error("total_memory_gib", "The host needs more memory than the 2 GiB reserve.")
        return data


class AlertFilterForm(forms.Form):
    q = forms.CharField(required=False, max_length=100, label="Search",
                        widget=forms.TextInput(attrs={"placeholder": "Search messages"}))
    severity = forms.ChoiceField(required=False, choices=[("", "Any severity")] + list(Alert.Severity.choices))
    kind = forms.ChoiceField(required=False, choices=[("", "Any kind")] + list(Alert.Kind.choices))
    host = forms.ModelChoiceField(required=False, queryset=Host.objects.none(), empty_label="Any host")
    include_resolved = forms.BooleanField(required=False, label="Include resolved")

    def __init__(self, *args, workspace=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["host"].queryset = Host.objects.filter(workspace=workspace) if workspace else Host.objects.none()


ADVANCE_CHOICES = {60: "+10 min", 360: "+1 hour", 720: "+2 hours"}


class AdvanceForm(forms.Form):
    ticks = forms.TypedChoiceField(coerce=int, choices=[(k, v) for k, v in ADVANCE_CHOICES.items()])
