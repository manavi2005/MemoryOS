from django.contrib import admin
from django.urls import include, path

from accounts import story

from . import health

urlpatterns = [
    path("admin/", admin.site.urls),
    path("accounts/", include("accounts.urls")),
    path("oauth/", include("allauth.urls")),
    path("policies/", include("policies.urls")),
    path("benchmarks/", include("benchmarks.urls")),
    path("api/v1/", include("fleet.api_urls")),
    path("api/v1/", include("benchmarks.api_urls")),
    path("api/v1/", include("policies.api_urls")),
    path("healthz/", health.healthz, name="healthz"),
    path("why/", story.why, name="why"),
    path("", include("fleet.urls")),
]

admin.site.site_header = "MemoryOS admin"
admin.site.site_title = "MemoryOS admin"
