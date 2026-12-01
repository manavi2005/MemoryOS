"""Placeholder. Replaced by the benchmarks implementation."""
from django.http import HttpResponse, JsonResponse
from django.views import View


def _todo(request, *args, **kwargs):
    return HttpResponse("Not built yet.", content_type="text/plain")


class _TodoView(View):
    def get(self, request, *args, **kwargs):
        return _todo(request)


benchmark_create = _todo

export_csv = _todo

export_json = _todo

benchmark_explain = _todo


class BenchmarkListView(_TodoView):
    pass


class BenchmarkDetailView(_TodoView):
    pass
