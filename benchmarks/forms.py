from django import forms

from engine.catalog import SCENARIOS, choices

from .models import BenchmarkRun

DURATION_CHOICES = [
    (360, "1 hour"),
    (720, "2 hours"),
    (1440, "4 hours"),
    (2160, "6 hours"),
]


class BenchmarkForm(forms.ModelForm):
    """Parameters for one head-to-head run. The risk budget is entered as a percent."""

    duration_ticks = forms.TypedChoiceField(
        label="Duration",
        choices=DURATION_CHOICES,
        coerce=int,
        initial=720,
        help_text="Simulated time on the digital twin. One tick is 10 seconds.",
    )
    risk_budget_pct = forms.FloatField(
        label="Risk budget (%)",
        min_value=0.1,
        max_value=20,
        initial=2.0,
        help_text="Largest share of 10-second intervals a VM's demand may exceed its forecast bound. 2 means 2%.",
    )

    class Meta:
        model = BenchmarkRun
        fields = ["name", "scenario", "vm_count", "host_memory_gib", "duration_ticks", "seed", "headroom_pct"]
        labels = {
            "name": "Name",
            "scenario": "Workload scenario",
            "vm_count": "Number of VMs",
            "host_memory_gib": "Host memory (GiB)",
            "seed": "Random seed",
            "headroom_pct": "Headroom (%)",
        }
        help_texts = {
            "name": "A short label so you can find this run later.",
            "scenario": "The mix of workloads the twin generates for every strategy.",
            "vm_count": "Between 4 and 80 microVMs on one host.",
            "host_memory_gib": "Physical memory, 16 to 1024 GiB. 2 GiB is kept for the host itself.",
            "seed": "Same seed and parameters give the same workload, so results are reproducible.",
            "headroom_pct": "Extra room MemoryOS keeps above its calibrated forecast, 0 to 50.",
        }

    field_order = [
        "name", "scenario", "vm_count", "host_memory_gib", "duration_ticks", "seed", "risk_budget_pct", "headroom_pct",
    ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["vm_count"].min_value = 4
        self.fields["vm_count"].max_value = 80
        self.fields["vm_count"].widget.attrs.update({"min": 4, "max": 80})
        self.fields["host_memory_gib"].widget.attrs.update({"min": 16, "max": 1024})
        self.fields["headroom_pct"].widget.attrs.update({"min": 0, "max": 50, "step": "0.5"})
        self.fields["risk_budget_pct"].widget.attrs.update({"step": "0.1"})
        if self.instance and self.instance.pk:
            self.fields["risk_budget_pct"].initial = round(self.instance.risk_budget * 100, 3)

    def clean_vm_count(self):
        value = self.cleaned_data["vm_count"]
        if value is None or not 4 <= value <= 80:
            raise forms.ValidationError("Choose between 4 and 80 VMs.")
        return value

    def clean_host_memory_gib(self):
        value = self.cleaned_data["host_memory_gib"]
        if value is None or not 16 <= value <= 1024:
            raise forms.ValidationError("Host memory must be between 16 and 1024 GiB.")
        return value

    def clean_headroom_pct(self):
        value = self.cleaned_data["headroom_pct"]
        if value is None or not 0 <= value <= 50:
            raise forms.ValidationError("Headroom must be between 0 and 50 percent.")
        return value

    def save(self, commit=True):
        run = super().save(commit=False)
        run.risk_budget = round(self.cleaned_data["risk_budget_pct"] / 100.0, 6)
        if commit:
            run.save()
        return run


class BenchmarkFilterForm(forms.Form):
    """GET filters for the benchmark list, so a search is a shareable URL."""

    q = forms.CharField(
        label="Name contains",
        required=False,
        max_length=100,
        widget=forms.TextInput(attrs={"type": "search", "placeholder": "Search by name"}),
    )
    scenario = forms.ChoiceField(label="Scenario", required=False, choices=[("", "Any scenario")] + choices(SCENARIOS))
    status = forms.ChoiceField(
        label="Status", required=False, choices=[("", "Any status")] + list(BenchmarkRun.Status.choices)
    )

    def filter(self, queryset):
        if not self.is_valid():
            return queryset
        data = self.cleaned_data
        if data.get("q"):
            queryset = queryset.filter(name__icontains=data["q"])
        if data.get("scenario"):
            queryset = queryset.filter(scenario=data["scenario"])
        if data.get("status"):
            queryset = queryset.filter(status=data["status"])
        return queryset
