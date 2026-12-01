import json
import time
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand

from intelligence.forecasting_service import model_path, train_and_save


class Command(BaseCommand):
    help = "Train the working-set forecaster on simulated fleets and save it to var/models/."

    def add_arguments(self, parser):
        parser.add_argument("--seed", type=int, default=0)
        parser.add_argument(
            "--quick", action="store_true", help="Smaller training set, for CI and first-time setup."
        )
        parser.add_argument(
            "--metrics-out",
            default=str(Path(settings.BASE_DIR) / "docs" / "evaluation" / "forecaster_training.json"),
            help="Where to write the held-out training metrics.",
        )

    def handle(self, *args, **options):
        kwargs = {"n_vms_per_scenario": 12, "ticks": 720} if options["quick"] else {}
        started = time.perf_counter()
        metrics = train_and_save(seed=options["seed"], **kwargs)
        elapsed = time.perf_counter() - started
        metrics = {"training_seconds": round(elapsed, 2), "quick": options["quick"], **metrics}

        out = Path(options["metrics_out"])
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(metrics, indent=2, sort_keys=True, default=float) + "\n")

        size_kib = model_path().stat().st_size / 1024
        self.stdout.write(self.style.SUCCESS(f"Saved {model_path()} ({size_kib:.0f} KiB) in {elapsed:.1f} s"))
        self.stdout.write(f"Metrics written to {out}")
