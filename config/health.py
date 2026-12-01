"""Health check for uptime monitors and deploy smoke tests. Never prints secrets."""

from django.conf import settings
from django.db import connection
from django.http import JsonResponse


def healthz(request):
    checks = {}
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
        checks["database"] = "ok"
    except Exception:  # noqa: BLE001 - report, never raise, from a health check
        checks["database"] = "error"

    from intelligence.forecasting_service import forecaster_status
    from intelligence.llm import llm_status

    checks["forecaster"] = forecaster_status()
    checks["language_model"] = llm_status()
    healthy = checks["database"] == "ok"
    return JsonResponse(
        {"status": "ok" if healthy else "degraded", "checks": checks, "debug": settings.DEBUG},
        status=200 if healthy else 503,
    )
