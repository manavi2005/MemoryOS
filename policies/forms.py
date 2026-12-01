from django import forms

from fleet.models import Host
from intelligence.policy_compiler import MAX_TEXT_CHARS

from .models import Policy

STATUS_FILTER_CHOICES = [("", "Any status")] + list(Policy.Status.choices)


class PolicyFilterForm(forms.Form):
    status = forms.ChoiceField(choices=STATUS_FILTER_CHOICES, required=False, label="Status")
    q = forms.CharField(required=False, max_length=80, label="Name contains")


class PolicyForm(forms.ModelForm):
    risk_budget_pct = forms.FloatField(
        label="Risk budget (%)",
        min_value=0.1,
        max_value=20,
        initial=2.0,
        help_text=(
            "The most 10-second intervals, in percent, in which a VM's demand may exceed its forecast bound. "
            "2 means at most 2 in 100. Lower is safer and reclaims less memory."
        ),
    )

    class Meta:
        model = Policy
        fields = [
            "name",
            "host",
            "headroom_pct",
            "min_vm_mib",
            "max_step_mib",
            "latency_budget_pct",
            "protect_latency_critical",
            "adaptive_enabled",
        ]
        labels = {
            "name": "Name",
            "host": "Applies to",
            "headroom_pct": "Headroom (%)",
            "min_vm_mib": "Minimum VM memory (MiB)",
            "max_step_mib": "Largest reclaim step (MiB per interval)",
            "latency_budget_pct": "Latency budget (% p99 increase)",
            "protect_latency_critical": "Protect latency-critical VMs",
            "adaptive_enabled": "Adaptive calibration",
        }
        help_texts = {
            "name": "A short name your team will recognise, for example \"Conservative fc-b1\".",
            "host": "Pick one host, or leave it on All hosts to cover the whole workspace.",
            "headroom_pct": "Extra memory kept above the forecast bound, as a percent of it (0 to 50).",
            "min_vm_mib": "MemoryOS never shrinks a VM below this much memory (at least 128 MiB).",
            "max_step_mib": "The most memory taken from one VM in one 10-second interval (64 to 8192 MiB).",
            "latency_budget_pct": "Allowed rise in p99 latency versus static allocation. Certification fails above it.",
            "protect_latency_critical": "Never reclaim memory from VMs marked latency-critical.",
            "adaptive_enabled": "Let the calibrator adjust the bound online so the miss rate tracks the risk budget when workloads drift.",
        }

    field_order = ["name", "host", "risk_budget_pct"]

    def __init__(self, *args, workspace, **kwargs):
        super().__init__(*args, **kwargs)
        self.workspace = workspace
        if self.instance.workspace_id is None:
            self.instance.workspace = workspace
        self.fields["host"].queryset = Host.objects.filter(workspace=workspace).order_by("name")
        self.fields["host"].empty_label = "All hosts"
        self.fields["host"].required = False
        if self.instance.pk and not self.is_bound:
            self.initial["risk_budget_pct"] = round(self.instance.risk_budget * 100, 3)

    def clean_name(self):
        name = (self.cleaned_data.get("name") or "").strip()
        if not name:
            raise forms.ValidationError("Give the policy a name.")
        clash = Policy.objects.filter(workspace=self.workspace, name__iexact=name)
        if self.instance.pk:
            clash = clash.exclude(pk=self.instance.pk)
        if clash.exists():
            raise forms.ValidationError(f"A policy named \"{name}\" already exists in this workspace. Choose another name.")
        return name

    def clean(self):
        cleaned = super().clean()
        pct = cleaned.get("risk_budget_pct")
        if pct is not None:
            self.instance.risk_budget = round(pct / 100.0, 6)
        return cleaned


class CompileForm(forms.Form):
    text = forms.CharField(
        label="Describe the policy",
        max_length=MAX_TEXT_CHARS,
        widget=forms.Textarea(
            attrs={
                "rows": 4,
                "placeholder": "Be conservative on fc-b1: keep 15% headroom, at most 1% risk, and leave latency-critical VMs alone.",
            }
        ),
        help_text=f"Plain English, up to {MAX_TEXT_CHARS:,} characters. Compiling only shows a preview; nothing is saved.",
    )


class SaveCompiledForm(forms.Form):
    name = forms.CharField(label="Policy name", max_length=80)
    token = forms.CharField(widget=forms.HiddenInput)


class CertifyForm(forms.Form):
    host = forms.ModelChoiceField(
        queryset=Host.objects.none(),
        label="Host to replay",
        empty_label=None,
        help_text="Replays this host's recorded telemetry plus two stress scenarios in the digital twin.",
    )

    def __init__(self, *args, policy, workspace, **kwargs):
        super().__init__(*args, **kwargs)
        queryset = Host.objects.filter(workspace=workspace).order_by("name")
        if policy.host_id:
            queryset = queryset.filter(pk=policy.host_id)
        self.fields["host"].queryset = queryset
