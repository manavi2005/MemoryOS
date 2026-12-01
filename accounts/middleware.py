from django.conf import settings
from django.contrib.auth.views import redirect_to_login


class LoginRequiredMiddleware:
    """
    Require a signed-in user for every page except the public prefixes in
    settings.PUBLIC_PATH_PREFIXES. API paths are listed there because they
    authenticate themselves and must answer 401 JSON, not an HTML redirect.
    """

    def __init__(self, get_response):
        self.get_response = get_response
        self.public_prefixes = tuple(settings.PUBLIC_PATH_PREFIXES)

    def __call__(self, request):
        if not request.user.is_authenticated and not request.path.startswith(self.public_prefixes):
            return redirect_to_login(request.get_full_path())
        return self.get_response(request)
