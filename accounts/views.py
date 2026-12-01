from django.contrib import messages
from django.contrib.auth import login, logout
from django.contrib.auth.views import LoginView
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST

from .forms import InviteMemberForm, SignInForm, SignUpForm
from .models import Membership
from .workspace import SESSION_KEY, ensure_personal_workspace, get_membership


class SignInView(LoginView):
    template_name = "accounts/login.html"
    authentication_form = SignInForm
    redirect_authenticated_user = True


def signup(request):
    if request.user.is_authenticated:
        return redirect("fleet:dashboard")
    form = SignUpForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        user = form.save()
        membership = ensure_personal_workspace(user)
        login(request, user, backend="django.contrib.auth.backends.ModelBackend")
        request.session[SESSION_KEY] = membership.workspace_id
        messages.success(request, "Welcome to MemoryOS. Spin up a demo fleet to see it work.")
        return redirect("fleet:dashboard")
    return render(request, "accounts/signup.html", {"form": form})


@require_POST
def logout_view(request):
    """POST only, so a link or image tag elsewhere cannot sign a user out."""
    logout(request)
    messages.info(request, "Signed out.")
    return redirect("accounts:login")


def workspace_settings(request):
    membership = get_membership(request)
    workspace = membership.workspace
    form = InviteMemberForm(request.POST or None, workspace=workspace)
    if request.method == "POST":
        if membership.role != Membership.Role.OWNER:
            raise PermissionDenied("Only the owner can add members.")
        if form.is_valid():
            Membership.objects.create(
                user=form.cleaned_data["user"], workspace=workspace, role=form.cleaned_data["role"]
            )
            messages.success(request, f"Added {form.cleaned_data['username']}.")
            return redirect("accounts:workspace")
    members = workspace.memberships.select_related("user")
    return render(
        request,
        "accounts/workspace.html",
        {"form": form, "members": members, "is_owner": membership.role == Membership.Role.OWNER},
    )
