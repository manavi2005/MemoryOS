from io import StringIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase

from fleet import demo
from fleet.models import Host


class SeedDemoDataTests(TestCase):
    def test_seed_is_non_destructive(self):
        rows = [{"name": "fc-a1", "scenario": "web_mix", "vm_count": 4, "seed": 11}]
        out = StringIO()
        with mock.patch.object(demo, "DEMO_HOSTS", rows), \
                mock.patch.object(demo, "STATIC_WARMUP_TICKS", 4), \
                mock.patch("fleet.management.commands.seed_demo_data.create_demo_fleet",
                           side_effect=lambda ws, user: demo.create_demo_fleet(ws, user, warmup_ticks=4, policy_ticks=4)), \
                mock.patch("benchmarks.runner.run_benchmark", side_effect=lambda run: run):
            call_command("seed_demo_data", "--username", "demo-test", "--password", "pw-demo-12345", stdout=out)
            call_command("seed_demo_data", "--username", "demo-test", stdout=out)
        user = get_user_model().objects.get(username="demo-test")
        self.assertTrue(user.check_password("pw-demo-12345"))
        self.assertEqual(Host.objects.filter(workspace__owner=user).count(), 1)
        self.assertIn("already has hosts", out.getvalue())
