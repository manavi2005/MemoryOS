from datetime import timedelta
from io import StringIO
from unittest import mock

from django.core.management import CommandError, call_command
from django.test import Client, TestCase
from django.utils import timezone

from accounts.models import Membership, Workspace
from accounts.workspace import SESSION_KEY
from fleet import demo
from fleet.lab import LabError, find_lab_hosts
from fleet.management.commands.prepare_demo import (
    DEMO_WORKSPACE_NAME,
    LAB_WORKSPACE_NAME,
    related_counts,
)
from fleet.models import AgentKey, Alert, ControllerDecision, Host, HostSample, MicroVM, VMSample
from policies.models import Certification, Policy
from policies.services import active_policy_for

from .helpers import make_twin, make_user, pass_certification

LAB_NAMES = [
    "fc-c-managed", "fc-c-static", "fc-e-managed", "fc-e-static", "fc-f-managed", "fc-f-static", "fc-lab", "lab-agent-1",
]
SMALL_DEMO_HOSTS = [
    {"name": "fc-a1", "scenario": "ai_sandboxes", "vm_count": 4, "seed": 11},
    {"name": "fc-b1", "scenario": "batch_heavy", "vm_count": 4, "seed": 13},
]
REAL_BUILD = demo.create_demo_fleet


def small_build(workspace, user):
    return REAL_BUILD(workspace, user, warmup_ticks=6, policy_ticks=6)


def agent_host(workspace, name):
    return Host.objects.create(workspace=workspace, name=name, total_memory_mib=7168, source=Host.Source.AGENT)


class PrepareDemoTests(TestCase):
    def setUp(self):
        # The demo user's existing workspace mixes old twins and real lab hosts, as on the owner's machine.
        self.user, self.old = make_user("demo")
        self.old_twin = make_twin(self.old, name="fc-a1", vms=4)
        self.lab_hosts = {name: agent_host(self.old, name) for name in LAB_NAMES}
        self.other_agent = agent_host(self.old, "edge-1")  # an agent host that is not a lab host
        self.lab_named_twin = make_twin(self.old, name="fc-d-sim", vms=4)  # lab-like name, but a twin

        managed = self.lab_hosts["fc-e-managed"]
        vm = MicroVM.objects.create(host=managed, vm_id="vm-0001", workload="web", allocated_mib=1024, last_seen_tick=3)
        HostSample.objects.create(host=managed, tick=3, used_mib=900, committed_mib=1024)
        VMSample.objects.create(vm=vm, tick=3, demand_mib=300, limit_mib=1024, resident_mib=300)
        AgentKey.issue(managed)

        # A workspace-wide policy certified on an old twin and on a lab host, and a policy scoped to one lab host.
        self.wide = Policy.objects.create(workspace=self.old, name="Balanced default", status=Policy.Status.ACTIVE)
        self.twin_cert = pass_certification(self.wide, self.old_twin)
        self.lab_cert = pass_certification(self.wide, managed)
        self.decision = ControllerDecision.objects.create(
            vm=vm, policy=self.wide, tick=3, action="inflate", delta_mib=-64, new_limit_mib=960, reason="test"
        )
        self.scoped = Policy.objects.create(
            workspace=self.old, name="Lab agent only", host=self.lab_hosts["lab-agent-1"], status=Policy.Status.DRAFT
        )
        pass_certification(self.scoped, self.lab_hosts["lab-agent-1"])
        self.lab_alert = Alert.objects.create(host=managed, severity="info", kind="policy", message="lab alert")
        Alert.objects.filter(pk=self.lab_alert.pk).update(created_at=timezone.now() - timedelta(days=3))
        self.assertEqual(active_policy_for(managed), self.wide)

        # Someone else's workspace with a lab-named host: never touched.
        self.stranger, self.stranger_ws = make_user("stranger")
        self.stranger_host = agent_host(self.stranger_ws, "fc-c-static")

        # Signed-in browsers for the demo user and for the stranger.
        self.browser = Client()
        self.browser.force_login(self.user)
        self.stranger_browser = Client()
        self.stranger_browser.force_login(self.stranger)

        self.lab_ids = [host.pk for host in self.lab_hosts.values()]
        self.lab_rows_before = related_counts(self.lab_ids)

    def run_command(self, *args):
        out = StringIO()
        with mock.patch.object(demo, "DEMO_HOSTS", SMALL_DEMO_HOSTS), \
                mock.patch.object(demo, "create_demo_fleet", side_effect=small_build) as builder, \
                mock.patch("benchmarks.runner.run_benchmark", side_effect=lambda run: run):
            if not any(str(arg).startswith("--history-hours") for arg in args):
                args = (*args, "--history-hours", "0")  # the full day is slow; one test below runs a short one
            call_command("prepare_demo", *args, stdout=out)
        return out.getvalue(), builder.call_count

    def snapshot(self):
        return {
            "workspaces": Workspace.objects.count(),
            "memberships": Membership.objects.count(),
            "hosts": list(Host.objects.order_by("pk").values_list("pk", "workspace_id")),
            "vms": MicroVM.objects.count(),
            "host samples": HostSample.objects.count(),
            "vm samples": VMSample.objects.count(),
            "decisions": list(ControllerDecision.objects.order_by("pk").values_list("pk", "policy_id")),
            "certifications": list(Certification.objects.order_by("pk").values_list("pk", "policy_id")),
            "policies": list(Policy.objects.order_by("pk").values_list("pk", "workspace_id", "name", "status")),
            "keys": AgentKey.objects.count(),
        }

    def workspace(self, name):
        return Workspace.objects.get(owner=self.user, name=name)

    def test_moves_lab_hosts_builds_demo_fleet_and_is_idempotent(self):
        out, builds = self.run_command()
        self.assertEqual(builds, 1)
        lab, sandbox = self.workspace(LAB_WORKSPACE_NAME), self.workspace(DEMO_WORKSPACE_NAME)

        # The user owns both new workspaces.
        for ws in (lab, sandbox):
            self.assertTrue(Membership.objects.filter(user=self.user, workspace=ws, role=Membership.Role.OWNER).exists())

        # Every lab host moved, with everything hanging off it; nothing else moved; no row was lost.
        self.assertEqual(sorted(Host.objects.filter(workspace=lab).values_list("name", flat=True)), sorted(LAB_NAMES))
        self.assertEqual(related_counts(self.lab_ids), self.lab_rows_before)
        self.assertEqual(
            sorted(Host.objects.filter(workspace=self.old).values_list("name", flat=True)), ["edge-1", "fc-a1", "fc-d-sim"]
        )
        self.stranger_host.refresh_from_db()
        self.assertEqual(self.stranger_host.workspace, self.stranger_ws)

        # The Real hardware page looks hosts up by workspace and name: it finds them in the lab workspace only.
        static, managed = find_lab_hosts(lab, "fc-e-static", "fc-e-managed")
        self.assertEqual(managed.vms.count(), 1)
        with self.assertRaises(LabError):
            find_lab_hosts(self.old, "fc-e-static", "fc-e-managed")

        # The scoped policy moved with its host; the wide one was copied and the lab records point at the copy.
        self.scoped.refresh_from_db()
        self.assertEqual(self.scoped.workspace, lab)
        copy = Policy.objects.get(workspace=lab, name="Balanced default")
        self.assertNotEqual(copy.pk, self.wide.pk)
        self.assertEqual(copy.status, Policy.Status.ACTIVE)
        self.wide.refresh_from_db()
        self.assertEqual(self.wide.workspace, self.old)
        self.assertEqual(copy.updated_at, self.wide.updated_at)
        self.lab_cert.refresh_from_db()
        self.decision.refresh_from_db()
        self.twin_cert.refresh_from_db()
        self.assertEqual(self.lab_cert.policy, copy)
        self.assertEqual(self.decision.policy, copy)
        self.assertEqual(self.twin_cert.policy, self.wide)
        # The policy in force on the lab host is still the same policy, now inside the lab workspace.
        self.assertEqual(active_policy_for(Host.objects.get(pk=self.lab_hosts["fc-e-managed"].pk)), copy)
        self.assertEqual(active_policy_for(self.old_twin), self.wide)

        # The demo fleet is built in its own workspace, with a certified policy in force on every host.
        twins = list(Host.objects.filter(workspace=sandbox).order_by("name"))
        self.assertEqual([h.name for h in twins], ["fc-a1", "fc-b1"])
        for host in twins:
            self.assertEqual(host.source, Host.Source.SIMULATED)
            self.assertEqual(host.sim_tick, 12)
            policy = active_policy_for(host)
            self.assertIsNotNone(policy, f"no policy in force on {host.name}")
            self.assertEqual(policy.workspace, sandbox)
            self.assertIn(f"{host.name}: 4 microVMs", out)
        self.assertNotIn("NO policy in force", out)

        from benchmarks.models import BenchmarkRun

        self.assertEqual(BenchmarkRun.objects.filter(workspace=sandbox).count(), 2)

        # The demo user's signed-in session now opens the demo workspace; the stranger's is untouched.
        self.assertEqual(self.browser.session[SESSION_KEY], sandbox.pk)
        self.assertNotIn(SESSION_KEY, self.stranger_browser.session)
        self.assertIn("A fresh sign-in opens it too.", out)
        self.assertIn("Moved 8 lab host(s) from 'demo's fleet'", out)

        # Old alerts are resolved in the demo workspace only; fresh ones stay open.
        demo_host = twins[0]
        old_alert = Alert.objects.create(host=demo_host, severity="warning", kind="squeeze", message="old")
        Alert.objects.filter(pk=old_alert.pk).update(created_at=timezone.now() - timedelta(days=2))
        fresh_alert = Alert.objects.create(host=demo_host, severity="warning", kind="squeeze", message="fresh")
        # Rehearsal switched the browser elsewhere; the next run points it back.
        session = self.browser.session
        session[SESSION_KEY] = lab.pk
        session.save()

        before = self.snapshot()
        out2, builds2 = self.run_command()
        self.assertEqual(builds2, 0)
        self.assertEqual(self.snapshot(), before)
        self.assertIn("No lab hosts left to move", out2)
        self.assertIn("Keeping the demo hosts already there: fc-a1, fc-b1", out2)
        self.assertIn("Reusing workspace", out2)
        old_alert.refresh_from_db()
        fresh_alert.refresh_from_db()
        self.lab_alert.refresh_from_db()
        self.assertTrue(old_alert.resolved)
        self.assertFalse(fresh_alert.resolved)
        self.assertFalse(self.lab_alert.resolved)  # the lab workspace's alerts are left alone
        self.assertEqual(self.browser.session[SESSION_KEY], sandbox.pk)
        self.assertEqual(BenchmarkRun.objects.filter(workspace=sandbox).count(), 2)

    def test_recertifies_when_no_policy_is_in_force(self):
        self.run_command("--skip-benchmarks")
        sandbox = self.workspace(DEMO_WORKSPACE_NAME)
        host = Host.objects.get(workspace=sandbox, name="fc-a1")
        policy = active_policy_for(host)
        # Editing the policy makes its certifications stale, so the twin would fall back to static allocation.
        policy.save()
        self.assertIsNone(active_policy_for(host))
        out, builds = self.run_command("--skip-benchmarks")
        self.assertEqual(builds, 0)
        self.assertIn("No policy is in force on fc-a1, fc-b1", out)
        self.assertEqual(active_policy_for(host), policy)
        self.assertEqual(Host.objects.filter(workspace=sandbox).count(), 2)

    def test_dry_run_saves_nothing(self):
        before = self.snapshot()
        out, builds = self.run_command("--dry-run")
        self.assertEqual(builds, 0)
        self.assertEqual(self.snapshot(), before)
        self.assertIn("Would build demo hosts fc-a1, fc-b1", out)
        self.assertIn("Would move 8 lab host(s)", out)
        self.assertIn("rolled back", out)
        self.assertNotIn(SESSION_KEY, self.browser.session)
        self.assertFalse(Workspace.objects.filter(name__in=[LAB_WORKSPACE_NAME, DEMO_WORKSPACE_NAME]).exists())

    def test_name_clash_in_lab_workspace_leaves_the_host(self):
        lab = Workspace.objects.create(name=LAB_WORKSPACE_NAME, slug="lab-real-firecracker", owner=self.user)
        Membership.objects.create(user=self.user, workspace=lab, role=Membership.Role.OWNER)
        agent_host(lab, "fc-lab")
        out, _builds = self.run_command("--skip-benchmarks")
        self.assertEqual(Host.objects.get(pk=self.lab_hosts["fc-lab"].pk).workspace, self.old)
        self.assertIn("Left fc-lab in", out)
        self.assertEqual(Workspace.objects.filter(owner=self.user, name=LAB_WORKSPACE_NAME).count(), 1)
        self.assertEqual(Host.objects.filter(workspace=lab).count(), len(LAB_NAMES))

    def test_history_pre_roll_runs_twins_forward_and_resolves_their_old_alerts(self):
        out, _builds = self.run_command("--skip-benchmarks", "--history-hours", "0.5")
        sandbox = Workspace.objects.get(name="Sandbox cloud (demo)")
        twins = list(Host.objects.filter(workspace=sandbox, source=Host.Source.SIMULATED))
        self.assertTrue(twins)
        for host in twins:
            self.assertGreaterEqual(host.sim_tick, 180)
            stale = Alert.objects.filter(host=host, resolved=False, tick__lt=host.sim_tick - 720)
            self.assertFalse(stale.exists())
        self.assertIn("forward to 0.5 simulated hours", out)
        out2, _ = self.run_command("--skip-benchmarks", "--history-hours", "0.5")
        self.assertNotIn("forward to", out2)  # already there: nothing more to run
        with self.assertRaises(CommandError):
            self.run_command("--history-hours", "100")

    def test_missing_user_is_a_clear_error(self):
        with self.assertRaisesMessage(CommandError, "There is no user named 'nobody'"):
            call_command("prepare_demo", "--username", "nobody", stdout=StringIO())
