from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.urls import Resolver404, resolve


class LoginRequiredMiddleware:
    """
    Require a signed-in user for every page except the public prefixes in
    settings.PUBLIC_PATH_PREFIXES and views marked with Django's
    @login_not_required (such as the public /why/ page). API paths are listed
    there because they authenticate themselves and must answer 401 JSON, not an
    HTML redirect.
    """

    def __init__(self, get_response):
        self.get_response = get_response
        self.public_prefixes = tuple(settings.PUBLIC_PATH_PREFIXES)

    def __call__(self, request):
        if (
            not request.user.is_authenticated
            and not request.path.startswith(self.public_prefixes)
            and not self._is_public_view(request)
        ):
            return redirect_to_login(request.get_full_path())
        return self.get_response(request)

    @staticmethod
    def _is_public_view(request):
        """True when the path resolves to a view marked @login_not_required. Unknown paths stay private."""
        try:
            match = resolve(request.path_info)
        except Resolver404:
            return False
        return getattr(match.func, "login_required", True) is False
