from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings

import benchmarks.views
import fleet.views
import policies.views
from accounts.workspace import ensure_personal_workspace
from common import ratelimit
from common.ratelimit import ai_allowed, client_ip
from intelligence.models import AIInteraction

User = get_user_model()


class ClientIpTests(SimpleTestCase):
    def request(self, forwarded=None, remote="203.0.113.9"):
        extra = {"REMOTE_ADDR": remote}
        if forwarded is not None:
            extra["HTTP_X_FORWARDED_FOR"] = forwarded
        return RequestFactory().get("/", **extra)

    def test_forwarded_for_is_ignored_without_trusted_proxies(self):
        self.assertEqual(client_ip(self.request("10.0.0.1")), "203.0.113.9")

    @override_settings(MEMORYOS_TRUSTED_PROXY_COUNT=1)
    def test_one_trusted_proxy_uses_the_address_it_appended(self):
        self.assertEqual(client_ip(self.request("10.0.0.1, 198.51.100.7", remote="172.16.0.2")), "198.51.100.7")
        # A client that sends no header did not come through the proxy: fall back to the socket address.
        self.assertEqual(client_ip(self.request(None, remote="172.16.0.2")), "172.16.0.2")

    @override_settings(MEMORYOS_TRUSTED_PROXY_COUNT=2)
    def test_two_trusted_proxies(self):
        self.assertEqual(client_ip(self.request("6.6.6.6, 198.51.100.7, 192.0.2.1")), "198.51.100.7")


class SharedAiLimitTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = User.objects.create_user("ai-user", password="pw-test-12345")
        self.workspace = ensure_personal_workspace(self.user).workspace
        self.request = RequestFactory().post("/")
        self.request.user = self.user

    def test_every_ai_entry_point_uses_the_one_shared_helper(self):
        for module in (fleet.views, policies.views, benchmarks.views):
            self.assertIs(module.ai_allowed, ratelimit.ai_allowed, module.__name__)

    @override_settings(MEMORYOS_AI_RATE_LIMIT=(10**6, 60), MEMORYOS_AI_DAILY_LIMIT=(3, 86400))
    def test_daily_limit_is_one_bucket_per_user(self):
        results = [ai_allowed(self.request, self.workspace)[0] for _ in range(5)]
        self.assertEqual(results, [True, True, True, False, False])

    def _paid_rows(self, workspace, count, route=AIInteraction.Route.LLM, input_tokens=0):
        AIInteraction.objects.bulk_create(
            [
                AIInteraction(workspace=workspace, user=self.user, feature="explainer", route=route,
                              input_digest=f"d{i}", input_tokens=input_tokens)
                for i in range(count)
            ]
        )

    @override_settings(MEMORYOS_AI_WORKSPACE_DAILY_MODEL_CALLS=3, MEMORYOS_AI_GLOBAL_DAILY_MODEL_CALLS=100)
    def test_workspace_cap_on_paid_model_calls(self):
        self._paid_rows(self.workspace, 2)
        self._paid_rows(self.workspace, 5, route=AIInteraction.Route.RULES)  # free routes do not count
        self.assertTrue(ai_allowed(self.request, self.workspace)[0])
        self._paid_rows(self.workspace, 1, route=AIInteraction.Route.FALLBACK, input_tokens=50)  # a paid failure
        allowed, retry_after = ai_allowed(self.request, self.workspace)
        self.assertFalse(allowed)
        self.assertGreater(retry_after, 0)
        # A brand new account in a fresh workspace has its own workspace budget...
        other = User.objects.create_user("fresh", password="pw-test-12345")
        other_ws = ensure_personal_workspace(other).workspace
        request = RequestFactory().post("/")
        request.user = other
        self.assertTrue(ai_allowed(request, other_ws)[0])

    @override_settings(MEMORYOS_AI_WORKSPACE_DAILY_MODEL_CALLS=100, MEMORYOS_AI_GLOBAL_DAILY_MODEL_CALLS=3)
    def test_global_cap_holds_across_new_accounts(self):
        self._paid_rows(self.workspace, 3)
        for i in range(3):
            user = User.objects.create_user(f"signup{i}", password="pw-test-12345")
            request = RequestFactory().post("/")
            request.user = user
            self.assertFalse(ai_allowed(request, ensure_personal_workspace(user).workspace)[0])
