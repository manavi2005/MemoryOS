from django.contrib.auth import SESSION_KEY as AUTH_SESSION_KEY
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.models import Membership
from accounts.workspace import SESSION_KEY, ensure_personal_workspace
from fleet.demo import create_twin_host

User = get_user_model()


def make_user(username, password="pw-test-12345"):
    user = User.objects.create_user(username=username, password=password)
    return user, ensure_personal_workspace(user).workspace


class SignUpThrottleTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def signup(self, username, **extra):
        return self.client.post(
            reverse("accounts:signup"),
            {"username": username, "password1": "a-long-pass-9182", "password2": "a-long-pass-9182"},
            **extra,
        )

    @override_settings(MEMORYOS_SIGNUP_RATE_LIMIT=(2, 3600))
    def test_new_accounts_per_ip_are_limited(self):
        for i in range(2):
            response = self.signup(f"user{i}")
            self.assertEqual(response.status_code, 302)
            self.client.post(reverse("accounts:logout"))
        response = self.signup("user-third")
        self.assertEqual(response.status_code, 429)
        self.assertContains(response, "Too many new accounts", status_code=429)
        self.assertFalse(User.objects.filter(username="user-third").exists())

    @override_settings(MEMORYOS_SIGNUP_RATE_LIMIT=(1, 3600))
    def test_a_spoofed_forwarded_for_header_does_not_reset_the_limit(self):
        self.assertEqual(self.signup("first", HTTP_X_FORWARDED_FOR="10.0.0.1").status_code, 302)
        self.client.post(reverse("accounts:logout"))
        response = self.signup("second", HTTP_X_FORWARDED_FOR="10.0.0.2")
        self.assertEqual(response.status_code, 429)

    @override_settings(MEMORYOS_SIGNUP_RATE_LIMIT=(1, 3600))
    def test_invalid_attempts_do_not_use_up_the_limit(self):
        bad = self.client.post(
            reverse("accounts:signup"), {"username": "typo", "password1": "a-long-pass-9182", "password2": "different-9182"}
        )
        self.assertEqual(bad.status_code, 200)
        self.assertEqual(self.signup("typo").status_code, 302)


class SignInThrottleTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user, _ws = make_user("alice", password="right-pass-123")

    def login(self, password, username="alice"):
        return self.client.post(reverse("accounts:login"), {"username": username, "password": password})

    @override_settings(MEMORYOS_LOGIN_FAILURE_LIMIT=(3, 900), MEMORYOS_LOGIN_RATE_LIMIT=(1000, 300))
    def test_failed_sign_ins_lock_the_username_even_with_the_right_password(self):
        for _ in range(3):
            self.assertEqual(self.login("wrong").status_code, 200)
        response = self.login("right-pass-123")
        self.assertEqual(response.status_code, 429)
        self.assertContains(response, "Too many sign-in attempts", status_code=429)
        self.assertNotIn(AUTH_SESSION_KEY, self.client.session)
        # The lock is per username: another account still signs in.
        make_user("bob", password="bob-pass-123")
        self.assertEqual(self.login("bob-pass-123", username="bob").status_code, 302)

    @override_settings(MEMORYOS_LOGIN_FAILURE_LIMIT=(1000, 900), MEMORYOS_LOGIN_RATE_LIMIT=(3, 300))
    def test_attempts_per_ip_are_limited(self):
        for _ in range(3):
            self.login("wrong")
        self.assertEqual(self.login("right-pass-123").status_code, 429)
        self.assertNotIn(AUTH_SESSION_KEY, self.client.session)

    def test_a_correct_sign_in_still_works(self):
        response = self.login("right-pass-123")
        self.assertEqual(response.status_code, 302)
        self.assertIn(AUTH_SESSION_KEY, self.client.session)


class WorkspaceSwitchTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.zed, self.team = make_user("zed")
        create_twin_host(self.team, "team-host", "web_mix", 4, 3)
        self.bob, self.own = make_user("bob", password="bob-pass-123")

    def test_invited_operator_reaches_the_team_workspace_after_a_real_sign_in(self):
        self.client.force_login(self.zed)
        self.client.post(reverse("accounts:workspace"), {"username": "bob", "role": "operator"})
        self.assertTrue(Membership.objects.filter(user=self.bob, workspace=self.team).exists())
        self.client.post(reverse("accounts:logout"))

        response = self.client.post(reverse("accounts:login"), {"username": "bob", "password": "bob-pass-123"})
        self.assertEqual(response.status_code, 302)
        page = self.client.get(reverse("accounts:workspace"))
        self.assertContains(page, "zed&#x27;s fleet")
        self.assertContains(page, reverse("accounts:switch_workspace"))

        response = self.client.post(reverse("accounts:switch_workspace"), {"workspace_id": self.team.pk})
        self.assertRedirects(response, reverse("fleet:dashboard"))
        self.assertEqual(self.client.session[SESSION_KEY], self.team.pk)
        hosts = self.client.get(reverse("fleet:host_list"))
        self.assertEqual(hosts.context["current_workspace"], self.team)
        self.assertContains(hosts, "team-host")

    def test_a_fresh_sign_in_opens_the_workspace_used_last(self):
        self.client.force_login(self.zed)
        self.client.post(reverse("accounts:workspace"), {"username": "bob", "role": "operator"})
        self.client.post(reverse("accounts:logout"))
        self.client.post(reverse("accounts:login"), {"username": "bob", "password": "bob-pass-123"})
        self.client.post(reverse("accounts:switch_workspace"), {"workspace_id": self.team.pk})
        self.client.post(reverse("accounts:logout"))

        self.client.post(reverse("accounts:login"), {"username": "bob", "password": "bob-pass-123"})
        self.assertEqual(self.client.get(reverse("fleet:host_list")).context["current_workspace"], self.team)

        self.client.post(reverse("accounts:switch_workspace"), {"workspace_id": self.own.pk})
        self.client.post(reverse("accounts:logout"))
        self.client.post(reverse("accounts:login"), {"username": "bob", "password": "bob-pass-123"})
        self.assertEqual(self.client.get(reverse("fleet:host_list")).context["current_workspace"], self.own)

    def test_cannot_switch_to_a_workspace_without_membership(self):
        self.client.force_login(self.bob)
        response = self.client.post(reverse("accounts:switch_workspace"), {"workspace_id": self.team.pk})
        self.assertEqual(response.status_code, 404)
        response = self.client.post(reverse("accounts:switch_workspace"), {"workspace_id": "abc"})
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.client.get(reverse("accounts:switch_workspace")).status_code, 405)
        self.assertNotEqual(self.client.session.get(SESSION_KEY), self.team.pk)
