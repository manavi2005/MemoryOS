from django.urls import path

from . import api, risk_dial
from . import lab

app_name = "fleet_api"

urlpatterns = [
    path("ingest/", api.ingest, name="ingest"),
    path("fleet/summary/", api.fleet_summary, name="fleet_summary"),
    path("hosts/<int:pk>/timeseries/", api.host_timeseries, name="host_timeseries"),
    path("vms/<int:pk>/timeseries/", api.vm_timeseries, name="vm_timeseries"),
    path("hosts/<int:pk>/risk-dial/", risk_dial.risk_dial_api, name="host_risk_dial"),
    path("public/stats/", api.public_stats, name="public_stats"),
    path("lab/live/", lab.lab_live_api, name="lab_live"),
]
