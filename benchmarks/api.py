"""Placeholder. Replaced by the benchmarks API implementation."""
from django.http import HttpResponse, JsonResponse
from django.views import View


def _todo(request, *args, **kwargs):
    return HttpResponse("Not built yet.", content_type="text/plain")


class _TodoView(View):
    def get(self, request, *args, **kwargs):
        return _todo(request)


def benchmark_results(request, *args, **kwargs):
    return JsonResponse({'error': 'not_built'}, status=501)

def benchmark_timeseries(request, *args, **kwargs):
    return JsonResponse({'error': 'not_built'}, status=501)
