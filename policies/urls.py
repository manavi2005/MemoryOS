from django.urls import path

from . import views

app_name = "policies"

urlpatterns = [
    path("", views.PolicyListView.as_view(), name="list"),
    path("new/", views.policy_create, name="create"),
    path("compile/", views.policy_compile, name="compile"),
    path("<int:pk>/", views.PolicyDetailView.as_view(), name="detail"),
    path("<int:pk>/edit/", views.policy_edit, name="edit"),
    path("<int:pk>/certify/", views.policy_certify, name="certify"),
    path("<int:pk>/activate/", views.policy_activate, name="activate"),
    path(
        "certifications/<int:pk>/explain/",
        views.certification_explain,
        name="certification_explain",
    ),
]
