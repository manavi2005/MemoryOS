"""A small fixed-window rate limiter on Django's cache. No extra dependencies.

Limits are per process when the cache is LocMemCache; a shared cache (Redis,
database) makes them global. Documented in docs/security.md.
"""

import time
from functools import wraps

from django.core.cache import cache
from django.http import JsonResponse


def hit(key, limit, window_seconds):
    """Count one request for `key`. Returns (allowed, retry_after_seconds)."""
    bucket = int(time.time() // window_seconds)
    cache_key = f"ratelimit:{key}:{window_seconds}:{bucket}"
    added = cache.add(cache_key, 1, timeout=window_seconds + 1)
    count = 1 if added else cache.incr(cache_key)
    if count > limit:
        retry_after = int(window_seconds - (time.time() % window_seconds)) + 1
        return False, retry_after
    return True, 0


def client_ip(request):
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR", "unknown")


def rate_limited_response(retry_after, message="Too many requests. Slow down and retry."):
    response = JsonResponse({"error": "rate_limited", "detail": message, "retry_after": retry_after}, status=429)
    response["Retry-After"] = str(retry_after)
    return response


def rate_limit(scope, limits, key_func=None):
    """
    Decorator for function views. `limits` is a list of (count, window_seconds).
    The default key is the user id when signed in, otherwise the client IP.
    """

    def decorator(view):
        @wraps(view)
        def wrapper(request, *args, **kwargs):
            if key_func is not None:
                ident = key_func(request)
            elif request.user.is_authenticated:
                ident = f"user:{request.user.pk}"
            else:
                ident = f"ip:{client_ip(request)}"
            for count, window in limits:
                allowed, retry_after = hit(f"{scope}:{ident}", count, window)
                if not allowed:
                    return rate_limited_response(retry_after)
            return view(request, *args, **kwargs)

        return wrapper

    return decorator
