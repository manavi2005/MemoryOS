from django.urls import path

from . import views

app_name = "accounts"

urlpatterns = [
    path("login/", views.SignInView.as_view(), name="login"),
    path("logout/", views.logout_view, name="logout"),
    path("signup/", views.signup, name="signup"),
    path("workspace/", views.workspace_settings, name="workspace"),
    path("workspace/switch/", views.switch_workspace, name="switch_workspace"),
]
