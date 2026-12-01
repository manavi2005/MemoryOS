from django.urls import path

from . import api

app_name = "fleet_api"

urlpatterns = [
    path("ingest/", api.ingest, name="ingest"),
    path("fleet/summary/", api.fleet_summary, name="fleet_summary"),
    path("hosts/<int:pk>/timeseries/", api.host_timeseries, name="host_timeseries"),
    path("vms/<int:pk>/timeseries/", api.vm_timeseries, name="vm_timeseries"),
    path("public/stats/", api.public_stats, name="public_stats"),
]
