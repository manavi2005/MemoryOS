from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login, logout
from django.contrib.auth.views import LoginView
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.shortcuts import redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from common.ratelimit import client_ip, hit, over_limit

from .forms import InviteMemberForm, SignInForm, SignUpForm
from .models import Membership
from .workspace import SESSION_KEY, ensure_personal_workspace, get_membership, mark_used

THROTTLED_SIGN_IN = "Too many sign-in attempts. Wait a few minutes and try again."
THROTTLED_SIGN_UP = "Too many new accounts from this network. Try again later."


def _username_key(raw):
    return (raw or "").strip().lower()[:150]


class SignInView(LoginView):
    """Django's LoginView with per-IP and per-username throttles on attempts."""

    template_name = "accounts/login.html"
    authentication_form = SignInForm
    redirect_authenticated_user = True

    def _throttled(self):
        # An unbound form, so the password is never checked while throttled.
        form = self.get_form_class()(self.request, initial={"username": self.request.POST.get("username", "")})
        response = self.render_to_response(self.get_context_data(form=form, throttle_message=THROTTLED_SIGN_IN))
        response.status_code = 429
        return response

    def post(self, request, *args, **kwargs):
        allowed, _retry = hit(f"login:ip:{client_ip(request)}", *settings.MEMORYOS_LOGIN_RATE_LIMIT)
        if not allowed:
            return self._throttled()
        username = _username_key(request.POST.get("username"))
        if username:
            over, _retry = over_limit(f"login-fail:user:{username}", *settings.MEMORYOS_LOGIN_FAILURE_LIMIT)
            if over:
                return self._throttled()
        return super().post(request, *args, **kwargs)

    def form_invalid(self, form):
        username = _username_key(self.request.POST.get("username"))
        if username:
            hit(f"login-fail:user:{username}", *settings.MEMORYOS_LOGIN_FAILURE_LIMIT)
        return super().form_invalid(form)


def signup(request):
    if request.user.is_authenticated:
        return redirect("fleet:dashboard")
    if request.method == "POST":
        ip_key = f"signup:ip:{client_ip(request)}"
        over, _retry = over_limit(ip_key, *settings.MEMORYOS_SIGNUP_RATE_LIMIT)
        if over:
            form = SignUpForm(initial={"username": request.POST.get("username", "")})
            return render(
                request, "accounts/signup.html", {"form": form, "throttle_message": THROTTLED_SIGN_UP}, status=429
            )
        form = SignUpForm(request.POST)
        if form.is_valid():
            user = form.save()
            hit(ip_key, *settings.MEMORYOS_SIGNUP_RATE_LIMIT)
            membership = ensure_personal_workspace(user)
            login(request, user, backend="django.contrib.auth.backends.ModelBackend")
            request.session[SESSION_KEY] = membership.workspace_id
            messages.success(request, "Welcome to MemoryOS. Spin up a demo fleet to see it work.")
            return redirect("fleet:dashboard")
    else:
        form = SignUpForm()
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
            messages.success(
                request,
                f"Added {form.cleaned_data['username']}. They can switch to {workspace.name} from their workspace page.",
            )
            return redirect("accounts:workspace")
    members = workspace.memberships.select_related("user")
    my_workspaces = Membership.objects.filter(user=request.user).select_related("workspace")
    return render(
        request,
        "accounts/workspace.html",
        {
            "form": form,
            "members": members,
            "is_owner": membership.role == Membership.Role.OWNER,
            "my_memberships": my_workspaces,
        },
    )


@require_POST
def switch_workspace(request):
    """Make another workspace the user belongs to the current one for this session."""
    try:
        workspace_id = int(request.POST.get("workspace_id", ""))
    except (TypeError, ValueError):
        raise Http404("No such workspace.")
    membership = (
        Membership.objects.filter(user=request.user, workspace_id=workspace_id).select_related("workspace").first()
    )
    if membership is None:
        raise Http404("No such workspace.")
    request.session[SESSION_KEY] = membership.workspace_id
    request._memoryos_membership = membership
    mark_used(membership)
    messages.success(request, f"Switched to {membership.workspace.name} ({membership.get_role_display()}).")
    next_url = request.POST.get("next", "")
    if next_url and url_has_allowed_host_and_scheme(
        next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return redirect(next_url)
    return redirect("fleet:dashboard")
