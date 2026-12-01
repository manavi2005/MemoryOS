"""A small fixed-window rate limiter on Django's cache. No extra dependencies.

Limits are per process when the cache is LocMemCache; a shared cache (Redis,
database) makes them global. The daily cap on paid model calls is counted from
the AI audit table instead, so it holds across processes. Documented in
docs/security.md.
"""

import time
from datetime import timedelta
from functools import wraps

from django.conf import settings
from django.core.cache import cache
from django.db.models import Q
from django.http import JsonResponse
from django.utils import timezone


def _cache_key(key, window_seconds):
    bucket = int(time.time() // window_seconds)
    return f"ratelimit:{key}:{window_seconds}:{bucket}"


def _retry_after(window_seconds):
    return int(window_seconds - (time.time() % window_seconds)) + 1


def hit(key, limit, window_seconds):
    """Count one request for `key`. Returns (allowed, retry_after_seconds)."""
    cache_key = _cache_key(key, window_seconds)
    added = cache.add(cache_key, 1, timeout=window_seconds + 1)
    count = 1 if added else cache.incr(cache_key)
    if count > limit:
        return False, _retry_after(window_seconds)
    return True, 0


def over_limit(key, limit, window_seconds):
    """Check `key` without counting a request. Returns (over, retry_after_seconds)."""
    count = cache.get(_cache_key(key, window_seconds)) or 0
    if count >= limit:
        return True, _retry_after(window_seconds)
    return False, 0


def client_ip(request):
    """
    The client's address for per-IP limits.

    REMOTE_ADDR unless settings.MEMORYOS_TRUSTED_PROXY_COUNT says how many
    proxies in front of the app append to X-Forwarded-For. The left part of
    that header is written by the client and is never trusted; the entry that
    many positions from the right is the address the outermost trusted proxy saw.
    """
    remote = request.META.get("REMOTE_ADDR", "") or "unknown"
    try:
        trusted = int(getattr(settings, "MEMORYOS_TRUSTED_PROXY_COUNT", 0) or 0)
    except (TypeError, ValueError):
        trusted = 0
    if trusted <= 0:
        return remote
    forwarded = [part.strip() for part in request.META.get("HTTP_X_FORWARDED_FOR", "").split(",") if part.strip()]
    if len(forwarded) < trusted:
        return remote
    return forwarded[-trusted]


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


# ---------------------------------------------------------------------------
# Requests that run the digital twin inside the web request
# ---------------------------------------------------------------------------


def simulation_allowed(request, workspace):
    """
    Count one simulation request (benchmark, advance, policy CI, new twin, demo
    fleet) against the per-user and per-workspace limits. Returns (allowed, retry_after).
    """
    limits = settings.MEMORYOS_SIMULATION_RATE_LIMITS
    keys = [(f"sim:user:{request.user.pk}", limits["user"])]
    if workspace is not None:
        keys.append((f"sim:workspace:{workspace.pk}", limits["workspace"]))
    for key, windows in keys:
        for count, window in windows:
            allowed, retry_after = hit(key, count, window)
            if not allowed:
                return False, retry_after
    return True, 0


# ---------------------------------------------------------------------------
# Language-model features
# ---------------------------------------------------------------------------

AI_DAY = timedelta(days=1)


def _paid_calls(queryset):
    """AI audit rows that stand for a call the model provider charged for."""
    from intelligence.models import AIInteraction

    return queryset.filter(Q(route=AIInteraction.Route.LLM) | Q(input_tokens__gt=0))


def _model_budget_left(workspace):
    """(allowed, retry_after): the persistent daily caps on paid model calls, per workspace and overall."""
    from intelligence.models import AIInteraction

    since = timezone.now() - AI_DAY
    recent = _paid_calls(AIInteraction.objects.filter(created_at__gte=since))
    checks = [(recent, settings.MEMORYOS_AI_GLOBAL_DAILY_MODEL_CALLS)]
    if workspace is not None:
        checks.insert(0, (recent.filter(workspace=workspace), settings.MEMORYOS_AI_WORKSPACE_DAILY_MODEL_CALLS))
    for queryset, cap in checks:
        if cap is not None and queryset.count() >= cap:
            oldest = queryset.order_by("created_at").values_list("created_at", flat=True).first()
            wait = (oldest + AI_DAY - timezone.now()).total_seconds() if oldest else AI_DAY.total_seconds()
            return False, max(1, int(wait) + 1)
    return True, 0


def ai_allowed(request, workspace=None):
    """
    The one gate for every AI entry point (policy compiler, certification,
    benchmark and VM explanations). Returns (allowed, retry_after_seconds).

    Checks the daily caps on paid model calls for the workspace and for the
    whole deployment first (they do not count anything), then counts this
    request against the user's per-minute and per-day limits, which every app
    shares under the same keys.
    """
    allowed, retry_after = _model_budget_left(workspace)
    if not allowed:
        return False, retry_after
    pk = request.user.pk
    for key, limits in (
        (f"ai:user:{pk}", settings.MEMORYOS_AI_RATE_LIMIT),
        (f"ai:daily:user:{pk}", settings.MEMORYOS_AI_DAILY_LIMIT),
    ):
        allowed, retry_after = hit(key, *limits)
        if not allowed:
            return False, retry_after
    return True, 0
