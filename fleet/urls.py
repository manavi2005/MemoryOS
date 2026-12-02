from django.urls import path
from django.urls import include, re_path

from . import advisor
from . import views
from . import lab

app_name = "fleet"

urlpatterns = [
    path("", views.dashboard, name="dashboard"),
    path("hosts/", views.HostListView.as_view(), name="host_list"),
    path("hosts/new/", views.host_create, name="host_create"),
    path("hosts/<int:pk>/", views.HostDetailView.as_view(), name="host_detail"),
    path("hosts/<int:pk>/advance/", views.host_advance, name="host_advance"),
    path("hosts/<int:pk>/keys/", views.AgentKeyView.as_view(), name="agent_keys"),
    path("vms/<int:pk>/", views.VMDetailView.as_view(), name="vm_detail"),
    path("vms/<int:pk>/explain/", views.vm_explain, name="vm_explain"),
    path("alerts/", views.alert_list, name="alert_list"),
    path("alerts/<int:pk>/resolve/", views.alert_resolve, name="alert_resolve"),
    path("demo/", views.demo_fleet, name="demo_fleet"),
    path("agent/memoryos-agent.py", views.agent_script, name="agent_script"),
    path("agent/memoryos_containers.py", views.agent_containers_script, name="agent_containers_script"),
    # Capacity advisor: the overcommit ratio for a host pool at a chosen risk. Observe only.
    path("fleet/advisor/", advisor.advisor_page, name="advisor"),
]

# The Real hardware page lives in its own namespace (fleet:lab:...), so the main nav can highlight it on its own.
lab_patterns = (
    [
        path("", lab.lab_page, name="page"),
        path("run-c/paired-run.png", lab.run_c_chart, name="run_c_chart"),
        re_path(r"^run-(?P<letter>[a-z])/paired-run\.png$", lab.run_chart, name="run_chart"),
    ],
    "lab",
)
urlpatterns += [path("fleet/lab/", include(lab_patterns))]
