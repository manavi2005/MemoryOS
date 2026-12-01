"""Placeholder. Replaced by the policies implementation."""
from django.http import HttpResponse, JsonResponse
from django.views import View


def _todo(request, *args, **kwargs):
    return HttpResponse("Not built yet.", content_type="text/plain")


class _TodoView(View):
    def get(self, request, *args, **kwargs):
        return _todo(request)


policy_create = _todo

policy_compile = _todo

policy_edit = _todo

policy_certify = _todo

policy_activate = _todo

certification_explain = _todo


class PolicyListView(_TodoView):
    pass


class PolicyDetailView(_TodoView):
    pass
