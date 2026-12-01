"""Placeholder. Replaced by the fleet implementation."""
from django.http import HttpResponse, JsonResponse
from django.views import View


def _todo(request, *args, **kwargs):
    return HttpResponse("Not built yet.", content_type="text/plain")


class _TodoView(View):
    def get(self, request, *args, **kwargs):
        return _todo(request)


dashboard = _todo

host_create = _todo

host_advance = _todo

alert_list = _todo

alert_resolve = _todo

demo_fleet = _todo

agent_script = _todo


class HostListView(_TodoView):
    pass


class HostDetailView(_TodoView):
    pass


class AgentKeyView(_TodoView):
    pass


class VMDetailView(_TodoView):
    pass
