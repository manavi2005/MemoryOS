from django.urls import path

from . import views

app_name = "policies_api"

urlpatterns = [
    path(
        "certifications/<int:pk>/series/",
        views.certification_series,
        name="certification_series",
    ),
]
