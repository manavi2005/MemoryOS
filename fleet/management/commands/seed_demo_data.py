"""Create a demo user, workspace, digital-twin fleet, and benchmarks. Never deletes anything."""

import os
import secrets

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand

from accounts.workspace import ensure_personal_workspace
from fleet.demo import create_demo_fleet
from fleet.models import Host

BENCHMARKS = [
    {"name": "AI sandboxes, 32 VMs", "scenario": "ai_sandboxes", "vm_count": 32, "duration_ticks": 720, "seed": 7},
    {"name": "Web and API mix, 24 VMs", "scenario": "web_mix", "vm_count": 24, "duration_ticks": 720, "seed": 8},
]


class Command(BaseCommand):
    help = "Seed a demo user with a digital-twin fleet and two benchmarks. Safe to run more than once."

    def add_arguments(self, parser):
        parser.add_argument("--username", default="demo")
        parser.add_argument("--password", default=None, help="Defaults to $DEMO_PASSWORD, else a generated one.")

    def handle(self, *args, **options):
        User = get_user_model()
        username = options["username"]
        user = User.objects.filter(username=username).first()
        if user is None:
            password = options["password"] or os.environ.get("DEMO_PASSWORD")
            generated = not password
            if generated:
                password = secrets.token_urlsafe(12)
            user = User.objects.create_user(username=username, password=password)
            self.stdout.write(self.style.SUCCESS(f"Created user '{username}'."))
            if generated:
                self.stdout.write(f"Generated password (shown once): {password}")
        else:
            self.stdout.write(f"User '{username}' already exists; leaving the password unchanged.")

        membership = ensure_personal_workspace(user)
        workspace = membership.workspace
        self.stdout.write(f"Workspace: {workspace.name}")

        if Host.objects.filter(workspace=workspace).exists():
            self.stdout.write("The workspace already has hosts; skipping the demo fleet.")
        else:
            hosts = create_demo_fleet(workspace, user)
            self.stdout.write(self.style.SUCCESS(f"Created demo fleet: {', '.join(h.name for h in hosts)}."))

        try:
            from benchmarks.models import BenchmarkRun
            from benchmarks.runner import run_benchmark
        except ImportError:
            self.stdout.write("Benchmark runner not available; skipping benchmarks.")
            return
        if BenchmarkRun.objects.filter(workspace=workspace).exists():
            self.stdout.write("The workspace already has benchmark runs; skipping benchmarks.")
            return
        for spec in BENCHMARKS:
            try:
                run = BenchmarkRun.objects.create(workspace=workspace, created_by=user, **spec)
                run_benchmark(run)
                self.stdout.write(self.style.SUCCESS(f"Ran benchmark '{spec['name']}'."))
            except Exception as exc:  # noqa: BLE001
                self.stdout.write(self.style.WARNING(f"Benchmark '{spec['name']}' failed: {exc}"))
        self.stdout.write("Done.")
