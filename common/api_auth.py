"""Authentication helpers for JSON endpoints.

API views live under /api/, which the login middleware leaves alone, so each
view states how it authenticates. Failures are JSON with a proper status code,
never a redirect to an HTML login page.
"""

from functools import wraps

from django.http import JsonResponse


def json_error(status, error, detail=""):
    return JsonResponse({"error": error, "detail": detail}, status=status)


def api_login_required(view):
    """Session-authenticated JSON endpoint: 401 JSON when not signed in."""

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return json_error(401, "authentication_required", "Sign in to use this endpoint.")
        return view(request, *args, **kwargs)

    return wrapper


def bearer_token(request):
    header = request.META.get("HTTP_AUTHORIZATION", "")
    if header.lower().startswith("bearer "):
        return header[7:].strip()
    return ""
