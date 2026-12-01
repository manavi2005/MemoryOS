import time
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from intelligence.evaluation import run_evaluation


class Command(BaseCommand):
    help = (
        "Run the reproducible MemoryOS evaluation on the digital twin (forecasting, calibration, benchmark, "
        "frontier, density, policy compiler, explanations, realistic tests) and write CSV, PNG, results.json "
        "and README.md."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--quick", action="store_true", help="Tiny fleets, ticks and grids (seconds); used by the tests."
        )
        parser.add_argument(
            "--llm",
            action="store_true",
            help="Also run the policy compiler through the language model (only when an API key is configured).",
        )
        parser.add_argument(
            "--out",
            default=str(Path(settings.BASE_DIR) / "docs" / "evaluation"),
            help="Output directory (default docs/evaluation).",
        )

    def handle(self, *args, **options):
        out = Path(options["out"])
        try:
            out.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise CommandError(f"Cannot create the output directory {out}: {exc}") from exc
        started = time.perf_counter()
        results = run_evaluation(
            out, quick=options["quick"], use_llm=options["llm"], log=lambda line: self.stdout.write(line)
        )
        elapsed = time.perf_counter() - started
        self.stdout.write(self.style.SUCCESS(f"Evaluation finished in {elapsed:.1f} s. README: {out / 'README.md'}"))
        for line in results["summary"]["headlines"]:
            self.stdout.write(f"  - {line}")
