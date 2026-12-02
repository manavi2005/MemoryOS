"""Get the Console ready for a live demo. Safe to run more than once, and it never deletes anything.

    python manage.py prepare_demo [--username demo] [--alert-age-hours 24] [--skip-benchmarks] [--dry-run]

What it does, in order:

1. Lab workspace. Creates (or reuses) "Lab (real Firecracker)", owned by the demo user, and moves the
   real Firecracker lab hosts into it from the other workspaces the user owns: agent hosts named
   fc-c-*, fc-d-*, fc-e-*, fc-f-*, fc-lab and lab-agent-1. A host's microVMs, samples, controller
   decisions, alerts, agent keys and certifications all point at the host, so they move with it.
   A policy scoped to a moved host moves with it. A workspace-wide policy that a moved host's
   certifications or decisions refer to stays where it is; a copy with the same settings, status and
   timestamps is made in the lab workspace, and the moved records point at the copy. That keeps every
   lab record inside one workspace, and the policy in force on each lab host stays what it was. The
   Real hardware page looks hosts up by workspace and name, so it finds them in the lab workspace.
2. Demo workspace. Creates (or reuses) "Sandbox cloud (demo)" and builds the one-click demo fleet in it
   with the current controller (fleet.demo.create_demo_fleet: 30 simulated minutes of static
   allocation, then the "Balanced default" policy certified and activated, then an hour under it).
   On every run it checks that a policy is in force on each demo host and certifies the default policy
   again where none is, so "+10 min" never falls back to static allocation on stage.
3. Benchmarks. Runs the two seed benchmarks in the demo workspace if it has none yet.
4. Alerts. Resolves open alerts older than --alert-age-hours (default 24) in the demo workspace.
5. Current workspace. Points every signed-in session of the demo user at the demo workspace.

Everything shown is simulated except the lab hosts, which hold recorded real-hardware telemetry.
"""

from datetime import timedelta
from importlib import import_module

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.text import slugify

from accounts.models import Membership, Workspace
from accounts.workspace import SESSION_KEY, ensure_personal_workspace, mark_used
from fleet import demo as demo_fleet
from fleet.models import AgentKey, Alert, ControllerDecision, Host, HostSample, MicroVM, VMSample
from policies.models import Certification, Policy
from policies.services import active_policies_by_host, adopt_default_policy

DEMO_WORKSPACE_NAME = "Sandbox cloud (demo)"
LAB_WORKSPACE_NAME = "Lab (real Firecracker)"
LAB_HOST_PREFIXES = ("fc-c-", "fc-d-", "fc-e-", "fc-f-")
LAB_HOST_NAMES = ("fc-lab", "lab-agent-1")
DEFAULT_ALERT_AGE_HOURS = 24
# The demo twins get a full day of simulated history: the capacity advisor's whole window, so its
# backtest has something to test. Charts show the last two simulated hours.
DEFAULT_HISTORY_HOURS = 24
TICKS_PER_HOUR = 360
ADVANCE_CHUNK = 720  # the most advance_host takes at once
RECENT_ALERT_TICKS = 720  # twin alerts older than the last two simulated hours are resolved
POLICY_NAME_MAX = 80  # Policy.name max_length


def lab_host_q():
    """Q for the real Firecracker lab hosts: agent hosts with one of the lab names."""
    names = Q(name__in=LAB_HOST_NAMES)
    for prefix in LAB_HOST_PREFIXES:
        names |= Q(name__startswith=prefix)
    return names & Q(source=Host.Source.AGENT)


def _free_slug(name):
    base = slugify(name) or "workspace"
    slug, n = base, 1
    while Workspace.objects.filter(slug=slug).exists():
        n += 1
        slug = f"{base}-{n}"
    return slug


def owned_workspace(user, name):
    """
    (workspace, created): the oldest workspace `user` owns with this name, created when there is none.
    The user gets an owner membership in it either way, so they can switch to it and press the buttons.
    """
    workspace = Workspace.objects.filter(owner=user, name=name).order_by("pk").first()
    created = workspace is None
    if created:
        workspace = Workspace.objects.create(name=name, slug=_free_slug(name), owner=user)
    membership, _ = Membership.objects.get_or_create(
        user=user, workspace=workspace, defaults={"role": Membership.Role.OWNER}
    )
    if membership.role != Membership.Role.OWNER:
        Membership.objects.filter(pk=membership.pk).update(role=Membership.Role.OWNER)
    return workspace, created


def _free_policy_name(workspace, name):
    """`name` if no policy in `workspace` has it, else `name (moved)`, `name (moved 2)` and so on."""
    taken = set(Policy.objects.filter(workspace=workspace).values_list("name", flat=True))
    if name not in taken:
        return name
    n = 1
    while True:
        suffix = " (moved)" if n == 1 else f" (moved {n})"
        candidate = name[: POLICY_NAME_MAX - len(suffix)] + suffix
        if candidate not in taken:
            return candidate
        n += 1


def _copy_policy(policy, workspace):
    """A copy of a workspace-wide `policy` in `workspace`, with the same settings, status and timestamps."""
    copy = Policy.objects.get(pk=policy.pk)
    copy.pk = None
    copy._state.adding = True
    copy.workspace = workspace
    copy.name = _free_policy_name(workspace, policy.name)
    if (
        copy.status == Policy.Status.ACTIVE
        and Policy.objects.filter(workspace=workspace, status=Policy.Status.ACTIVE, host__isnull=True).exists()
    ):
        # The lab workspace already has a workspace-wide policy in force; do not add a second one.
        copy.status = Policy.Status.CERTIFIED
    copy.save()
    # Keep the original timestamps, so certifications made after the last edit still count as fresh.
    Policy.objects.filter(pk=copy.pk).update(created_at=policy.created_at, updated_at=policy.updated_at)
    return copy


def related_counts(host_ids):
    """How many rows hang off these hosts, by kind, for the report."""
    return {
        "microVMs": MicroVM.objects.filter(host_id__in=host_ids).count(),
        "host samples": HostSample.objects.filter(host_id__in=host_ids).count(),
        "VM samples": VMSample.objects.filter(vm__host_id__in=host_ids).count(),
        "decisions": ControllerDecision.objects.filter(vm__host_id__in=host_ids).count(),
        "alerts": Alert.objects.filter(host_id__in=host_ids).count(),
        "certifications": Certification.objects.filter(host_id__in=host_ids).count(),
        "agent keys": AgentKey.objects.filter(host_id__in=host_ids).count(),
    }


def settle_lab_policies(lab):
    """
    Make the policies that the lab workspace's hosts refer to live in the lab workspace too.
    Returns a list of plain sentences saying what changed. Uses QuerySet.update throughout, which keeps
    Policy.updated_at, so no certification goes stale.
    """
    notes = []
    host_ids = list(Host.objects.filter(workspace=lab).values_list("pk", flat=True))
    if not host_ids:
        return notes

    # Policies that apply to one lab host only: they belong with that host.
    for policy in Policy.objects.filter(host_id__in=host_ids).exclude(workspace=lab).select_related("host", "workspace"):
        name = _free_policy_name(lab, policy.name)
        Policy.objects.filter(pk=policy.pk).update(workspace=lab, name=name)
        renamed = f"; it is renamed '{name}' because that name was taken" if name != policy.name else ""
        notes.append(
            f"Policy '{policy.name}' moves from '{policy.workspace.name}' with {policy.host.name}, "
            f"the only host it applies to{renamed}."
        )

    # Workspace-wide policies that lab certifications or decisions refer to: copy, then point the lab records at the copy.
    referenced = set(
        Certification.objects.filter(host_id__in=host_ids).exclude(policy__workspace=lab).values_list("policy_id", flat=True)
    )
    referenced |= set(
        ControllerDecision.objects.filter(vm__host_id__in=host_ids, policy__isnull=False)
        .exclude(policy__workspace=lab)
        .values_list("policy_id", flat=True)
    )
    for policy in Policy.objects.filter(pk__in=referenced).select_related("workspace").order_by("pk"):
        if policy.host_id is not None:
            # Scoped to a host outside the lab workspace; the app never certifies such a policy on another host.
            notes.append(
                f"Policy '{policy.name}' stays in '{policy.workspace.name}': it is scoped to a host outside the lab "
                "workspace, yet a lab host's records refer to it. Check it by hand."
            )
            continue
        copy = _copy_policy(policy, lab)
        certs = Certification.objects.filter(host_id__in=host_ids, policy=policy).update(policy=copy)
        decisions = ControllerDecision.objects.filter(vm__host_id__in=host_ids, policy=policy).update(policy=copy)
        status = copy.get_status_display().lower()
        notes.append(
            f"Workspace-wide policy '{policy.name}' in '{policy.workspace.name}' is copied as '{copy.name}' ({status}); "
            f"{certs} certification(s) and {decisions} decision(s) on lab hosts point at the copy. "
            "The original stays, with its other certifications."
        )
    return notes


def move_lab_hosts(user, lab):
    """
    Move the user's lab hosts from the other workspaces they own into `lab`.
    Returns {"moved": [(host name, from workspace)], "clashes": [...], "counts": {...}, "policy_notes": [...]}.
    """
    sources = (
        Workspace.objects.filter(Q(owner=user) | Q(memberships__user=user, memberships__role=Membership.Role.OWNER))
        .exclude(pk=lab.pk)
        .distinct()
    )
    candidates = list(
        Host.objects.filter(workspace__in=sources).filter(lab_host_q()).select_related("workspace").order_by("name", "pk")
    )
    taken = set(Host.objects.filter(workspace=lab).values_list("name", flat=True))
    moving, clashes = [], []
    for host in candidates:
        if host.name in taken:
            clashes.append((host.name, host.workspace.name))
            continue
        taken.add(host.name)
        moving.append(host)
    ids = [host.pk for host in moving]
    counts = related_counts(ids) if ids else {}
    with transaction.atomic():
        if ids:
            Host.objects.filter(pk__in=ids).update(workspace=lab)
        policy_notes = settle_lab_policies(lab)
    return {
        "moved": [(host.name, host.workspace.name) for host in moving],
        "clashes": clashes,
        "counts": counts,
        "policy_notes": policy_notes,
    }


def demo_host_names():
    return [row["name"] for row in demo_fleet.DEMO_HOSTS]


def policies_in_force(workspace):
    """[(host, policy or None)] for the demo hosts in `workspace`, by name."""
    hosts = list(Host.objects.filter(workspace=workspace, name__in=demo_host_names()).order_by("name"))
    in_force = active_policies_by_host(workspace, hosts)
    return [(host, in_force[host.pk]) for host in hosts]


def resolve_old_alerts(workspace, age_hours):
    """
    Mark open alerts older than `age_hours` resolved, and twin alerts from before the last two simulated
    hours (RECENT_ALERT_TICKS). Returns (resolved, still open).
    """
    cutoff = timezone.now() - timedelta(hours=age_hours)
    open_alerts = Alert.objects.filter(host__workspace=workspace, resolved=False)
    resolved = open_alerts.filter(created_at__lt=cutoff).update(resolved=True)
    for host in Host.objects.filter(workspace=workspace, source=Host.Source.SIMULATED).only("pk", "sim_tick"):
        resolved += open_alerts.filter(
            host=host, tick__isnull=False, tick__lt=host.sim_tick - RECENT_ALERT_TICKS
        ).update(resolved=True)
    return resolved, open_alerts.count()


def extend_history(hosts, hours, advance):
    """Advance each twin until it has `hours` of simulated history. Returns {host name: ticks added}."""
    target = int(hours * TICKS_PER_HOUR)
    added = {}
    for host in hosts:
        start = host.sim_tick
        while host.sim_tick < target:
            advance(host, min(ADVANCE_CHUNK, target - host.sim_tick))
            host.refresh_from_db(fields=["sim_tick"])
        if host.sim_tick > start:
            added[host.name] = host.sim_tick - start
    return added


def static_after(rows):
    """True when any demo host still has no policy in force: never run those forward (they would drain)."""
    return any(policy is None for _host, policy in rows)


def point_sessions_at(user, workspace, write=True):
    """
    Make `workspace` current in every unexpired session of `user`.
    Returns (changed, already current), or None when the session engine keeps no table to search.
    """
    store_cls = import_module(settings.SESSION_ENGINE).SessionStore
    get_model = getattr(store_cls, "get_model_class", None)
    if get_model is None:
        return None
    changed = already = 0
    user_key = str(user.pk)
    for row in get_model().objects.filter(expire_date__gt=timezone.now()).only("session_key", "session_data"):
        data = store_cls().decode(row.session_data)
        if str(data.get("_auth_user_id")) != user_key:
            continue
        if data.get(SESSION_KEY) == workspace.pk:
            already += 1
            continue
        if write:
            store = store_cls(session_key=row.session_key)
            store[SESSION_KEY] = workspace.pk
            store.save()
        changed += 1
    return changed, already


class Command(BaseCommand):
    help = (
        "Get the Console ready for a live demo: a fresh 'Sandbox cloud (demo)' workspace with a certified policy "
        "in force, the real Firecracker lab hosts moved to 'Lab (real Firecracker)', old alerts resolved. "
        "Safe to run more than once; never deletes anything."
    )

    def add_arguments(self, parser):
        parser.add_argument("--username", default="demo", help="The demo user (default: demo). It must exist.")
        parser.add_argument(
            "--alert-age-hours",
            type=float,
            default=DEFAULT_ALERT_AGE_HOURS,
            help="Resolve open alerts in the demo workspace older than this many hours (default 24; 0 resolves all).",
        )
        parser.add_argument(
            "--skip-benchmarks", action="store_true", help="Do not run the two seed benchmarks in the demo workspace."
        )
        parser.add_argument(
            "--history-hours",
            type=float,
            default=DEFAULT_HISTORY_HOURS,
            help="Give each demo twin at least this many hours of simulated history (default 24, the capacity "
            "advisor's window; 0 keeps the 90 minutes the demo fleet is built with).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Say what would change and save nothing. The demo fleet and benchmarks are not built.",
        )

    # -- output helpers ---------------------------------------------------------------

    def say(self, text):
        self.stdout.write(text)

    def done(self, text):
        self.stdout.write(self.style.SUCCESS(text))

    def warn(self, text):
        self.stdout.write(self.style.WARNING(text))

    @staticmethod
    def _created(created, dry_run):
        if not created:
            return "Reusing"
        return "Would create" if dry_run else "Created"

    # -- steps ------------------------------------------------------------------------

    def handle(self, *args, **options):
        if options["alert_age_hours"] < 0:
            raise CommandError("--alert-age-hours cannot be negative.")
        if not 0 <= options["history_hours"] <= 72:
            raise CommandError("--history-hours must be between 0 and 72.")
        user = get_user_model().objects.filter(username=options["username"]).first()
        if user is None:
            raise CommandError(
                f"There is no user named '{options['username']}'. Create it first with "
                f"'python manage.py seed_demo_data --username {options['username']}'."
            )
        dry_run = options["dry_run"]
        if dry_run:
            self.warn("Dry run: nothing below is saved, and the demo fleet and benchmarks are not built.")
            with transaction.atomic():
                self.prepare(user, options, dry_run=True)
                transaction.set_rollback(True)
            self.warn("Dry run finished; every change above was rolled back.")
            return
        self.prepare(user, options, dry_run=False)

    def prepare(self, user, options, dry_run):
        # The lab workspace first, so the demo workspace is the newer of the two.
        lab = self.step_lab(user, dry_run)
        demo = self.step_demo_fleet(user, dry_run, options["history_hours"])
        self.step_benchmarks(user, demo, skip=options["skip_benchmarks"] or dry_run)
        self.step_alerts(demo, options["alert_age_hours"], dry_run)
        self.step_sessions(user, demo, dry_run)
        self.say("")
        if dry_run:
            return
        self.done(f"Ready. Demo workspace: '{demo.name}'. Real lab hosts: '{lab.name}'.")
        self.say(
            "Next: restart the Console, sign in as "
            f"'{user.username}', and check that the workspace chip at the top right reads '{demo.name}'. "
            "The full checklist is in docs/demo-prep.md."
        )

    def step_lab(self, user, dry_run):
        self.say("")
        self.say("1. Real Firecracker lab hosts")
        lab, created = owned_workspace(user, LAB_WORKSPACE_NAME)
        self.say(f"   {self._created(created, dry_run)} workspace '{lab.name}' (owner: {user.username}).")
        report = move_lab_hosts(user, lab)
        if report["moved"]:
            by_source = {}
            for name, source in report["moved"]:
                by_source.setdefault(source, []).append(name)
            verb = "Would move" if dry_run else "Moved"
            for source, names in by_source.items():
                self.done(f"   {verb} {len(names)} lab host(s) from '{source}': {', '.join(names)}.")
            moved_with = ", ".join(f"{n:,} {kind}" for kind, n in report["counts"].items())
            self.say(f"   With them go: {moved_with}.")
        else:
            self.say("   No lab hosts left to move; they are already in the lab workspace.")
        for name, source in report["clashes"]:
            self.warn(
                f"   Left {name} in '{source}': '{lab.name}' already has a host with that name. Nothing was merged or deleted."
            )
        for note in report["policy_notes"]:
            self.say(f"   {note}")
        total = Host.objects.filter(workspace=lab).count()
        self.say(f"   '{lab.name}' now holds {total} host(s). The Real hardware page reads them there.")
        return lab

    def step_demo_fleet(self, user, dry_run, history_hours=0):
        self.say("")
        self.say("2. Demo fleet (digital twins, simulated)")
        demo, created = owned_workspace(user, DEMO_WORKSPACE_NAME)
        self.say(f"   {self._created(created, dry_run)} workspace '{demo.name}' (owner: {user.username}).")
        names = demo_host_names()
        existing = set(Host.objects.filter(workspace=demo, name__in=names).values_list("name", flat=True))
        missing = [name for name in names if name not in existing]
        if existing:
            self.say(f"   Keeping the demo hosts already there: {', '.join(sorted(existing))}.")
        if missing and dry_run:
            self.say(f"   Would build demo hosts {', '.join(missing)} with the current controller.")
        elif missing:
            self.say(
                f"   Building {', '.join(missing)} with the current controller: 30 simulated minutes of static "
                "allocation, then the 'Balanced default' policy certified and activated, then an hour under it. "
                "This takes several seconds."
            )
            built = demo_fleet.create_demo_fleet(demo, user)
            self.done(f"   Built {', '.join(host.name for host in built)}.")

        rows = policies_in_force(demo)
        static = [host for host, policy in rows if policy is None]
        if static and dry_run:
            self.say(f"   Would certify 'Balanced default' again on {', '.join(h.name for h in static)} (no policy in force).")
        elif static:
            self.say(
                f"   No policy is in force on {', '.join(h.name for h in static)}; certifying 'Balanced default' there again."
            )
            adopt_default_policy(demo, user, static)
            rows = policies_in_force(demo)
        if history_hours and not dry_run and not static_after(rows):
            from fleet.twin_service import advance_host

            twins = [host for host, _policy in rows if host.sim_tick < history_hours * TICKS_PER_HOUR]
            if twins:
                self.say(
                    f"   Running {', '.join(h.name for h in twins)} forward to {history_hours:g} simulated hours under "
                    "the policy in force, so the capacity advisor has a day of history. This takes about half a minute."
                )
                extend_history(twins, history_hours, advance_host)
                rows = policies_in_force(demo)
        for host, policy in rows:
            vms = host.vms.count()
            if policy is not None:
                self.say(f"   {host.name}: {vms} microVMs, tick {host.sim_tick}, policy in force: {policy.name}.")
            elif not dry_run:
                self.warn(
                    f"   {host.name}: {vms} microVMs, NO policy in force, so '+10 min' would run static allocation. "
                    "Open Policies, certify a policy on this host, and check before the demo."
                )
        return demo

    def step_benchmarks(self, user, demo, skip):
        self.say("")
        self.say("3. Benchmarks (simulated)")
        try:
            from benchmarks.models import BenchmarkRun
            from benchmarks.runner import run_benchmark

            from .seed_demo_data import BENCHMARKS
        except ImportError:
            self.say("   The benchmark runner is not available; skipping.")
            return
        existing = list(BenchmarkRun.objects.filter(workspace=demo).order_by("pk"))
        if existing:
            for run in existing:
                self.say(f"   Keeping '{run.name}' ({run.get_status_display()}): {run.get_absolute_url()}")
            return
        if skip:
            self.say(f"   Skipped. Would run: {', '.join(spec['name'] for spec in BENCHMARKS)}.")
            return
        for spec in BENCHMARKS:
            try:
                run = BenchmarkRun.objects.create(workspace=demo, created_by=user, **spec)
                run_benchmark(run)
                run.refresh_from_db()
                if run.status == BenchmarkRun.Status.FAILED:
                    self.warn(f"   '{spec['name']}' failed: {run.error[:200]}")
                else:
                    self.done(f"   Ran '{spec['name']}': {run.get_absolute_url()}")
            except Exception as exc:  # noqa: BLE001 - one failed benchmark must not stop the rest
                self.warn(f"   '{spec['name']}' failed: {exc}")

    def step_alerts(self, demo, age_hours, dry_run):
        self.say("")
        self.say("4. Alerts in the demo workspace")
        resolved, still_open = resolve_old_alerts(demo, age_hours)
        verb = "Would resolve" if dry_run else "Resolved"
        self.say(
            f"   {verb} {resolved} open alert(s) older than {age_hours:g} hour(s), or from before a twin's last two "
            f"simulated hours; {still_open} remain open."
        )

    def step_sessions(self, user, demo, dry_run):
        self.say("")
        self.say("5. Current workspace")
        result = point_sessions_at(user, demo, write=not dry_run)
        if result is None:
            self.warn(
                "   This session engine keeps no table to search, so signed-in sessions were not changed. "
                f"After signing in, switch to '{demo.name}' on the Workspace page."
            )
            return
        changed, already = result
        verb = "Would point" if dry_run else "Pointed"
        self.say(
            f"   {verb} {changed} signed-in session(s) of {user.username} at '{demo.name}'; "
            f"{already} already pointed there."
        )
        # A session with no workspace in it (a fresh sign-in) opens the workspace used last: make that the demo.
        if not dry_run:
            membership = Membership.objects.filter(user=user, workspace=demo).first()
            if membership is not None:
                mark_used(membership)
        fallback = ensure_personal_workspace(user).workspace
        if fallback.pk == demo.pk:
            self.say("   A fresh sign-in opens it too.")
        else:
            self.say(
                f"   A fresh sign-in opens '{fallback.name}' instead (the workspace this user used last). "
                f"After signing in, click the workspace chip and press Switch next to '{demo.name}'."
            )
