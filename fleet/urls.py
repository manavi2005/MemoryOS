from django.urls import path

from . import views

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
]
