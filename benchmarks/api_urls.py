from django.urls import path

from . import api

app_name = "benchmarks_api"

urlpatterns = [
    path("benchmarks/<int:pk>/results/", api.benchmark_results, name="results"),
    path("benchmarks/<int:pk>/timeseries/", api.benchmark_timeseries, name="timeseries"),
]
