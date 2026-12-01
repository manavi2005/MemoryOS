from django.urls import path

from . import views

app_name = "benchmarks"

urlpatterns = [
    path("", views.BenchmarkListView.as_view(), name="list"),
    path("new/", views.benchmark_create, name="create"),
    path("<int:pk>/", views.BenchmarkDetailView.as_view(), name="detail"),
    path("<int:pk>/export.csv", views.export_csv, name="export_csv"),
    path("<int:pk>/export.json", views.export_json, name="export_json"),
    path("<int:pk>/explain/", views.benchmark_explain, name="explain"),
]
