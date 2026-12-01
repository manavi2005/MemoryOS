"""Placeholder. Replaced by the fleet API implementation."""
from django.http import HttpResponse, JsonResponse
from django.views import View


def _todo(request, *args, **kwargs):
    return HttpResponse("Not built yet.", content_type="text/plain")


class _TodoView(View):
    def get(self, request, *args, **kwargs):
        return _todo(request)


def ingest(request, *args, **kwargs):
    return JsonResponse({'error': 'not_built'}, status=501)

def fleet_summary(request, *args, **kwargs):
    return JsonResponse({'error': 'not_built'}, status=501)

def host_timeseries(request, *args, **kwargs):
    return JsonResponse({'error': 'not_built'}, status=501)

def vm_timeseries(request, *args, **kwargs):
    return JsonResponse({'error': 'not_built'}, status=501)

def public_stats(request, *args, **kwargs):
    return JsonResponse({'error': 'not_built'}, status=501)
