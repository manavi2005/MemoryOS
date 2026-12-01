from django.conf import settings

from .workspace import get_membership


def workspace(request):
    """Expose the current workspace and the user's role to every template."""
    context = {"google_login_enabled": settings.GOOGLE_LOGIN_ENABLED}
    if getattr(request, "user", None) is not None and request.user.is_authenticated:
        membership = get_membership(request)
        context.update(
            {
                "current_membership": membership,
                "current_workspace": membership.workspace,
                "can_edit": membership.can_edit,
            }
        )
    return context
