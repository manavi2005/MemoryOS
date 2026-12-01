"""Generate the ER diagram from the live Django models, so it never drifts.

Usage (from the repository root):
    python docs/data_model/generate_er_diagram.py

Writes er_diagram.dot next to this file and, if Graphviz `dot` is installed,
er_diagram.png and er_diagram.pdf.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.development")

import django  # noqa: E402

django.setup()

from django.apps import apps  # noqa: E402
from django.db import models  # noqa: E402

APPS = ["accounts", "fleet", "policies", "benchmarks", "intelligence"]
COLORS = {
    "accounts": "#eef0ff",
    "fleet": "#e7f5ef",
    "policies": "#fdf3e1",
    "benchmarks": "#e8f0fe",
    "intelligence": "#fbe9fb",
}


def field_type(field):
    if isinstance(field, models.ForeignKey):
        return "FK"
    if isinstance(field, models.OneToOneField):
        return "1:1"
    return field.get_internal_type().replace("Field", "")


def node(model):
    label = model._meta.app_label
    rows = [f'<tr><td colspan="2" bgcolor="#1f2328"><font color="white"><b>{model.__name__}</b></font></td></tr>']
    for field in model._meta.concrete_fields:
        name = field.name + ("_id" if field.is_relation else "")
        marker = " (PK)" if field.primary_key else ""
        rows.append(f'<tr><td align="left">{name}{marker}</td><td align="left"><font color="#5a6472">{field_type(field)}</font></td></tr>')
    for m2m in model._meta.local_many_to_many:
        rows.append(f'<tr><td align="left">{m2m.name}</td><td align="left">M2M</td></tr>')
    table = "".join(rows)
    return (
        f'  "{label}.{model.__name__}" [shape=plaintext, label=<'
        f'<table border="0" cellborder="1" cellspacing="0" cellpadding="4" bgcolor="{COLORS[label]}">{table}</table>>];'
    )


def edges(model):
    out = []
    for field in model._meta.concrete_fields:
        if field.is_relation and field.related_model is not None:
            target = field.related_model
            on_delete = getattr(field.remote_field, "on_delete", None)
            policy = on_delete.__name__ if on_delete else ""
            out.append(
                f'  "{model._meta.app_label}.{model.__name__}" -> "{target._meta.app_label}.{target.__name__}" '
                f'[label="{field.name}\\n{policy}", fontsize=9, color="#8a93a0"];'
            )
    return out


def main():
    lines = [
        "digraph MemoryOS {",
        '  graph [rankdir=LR, fontname="Helvetica", splines=true, nodesep=0.5, ranksep=1.1];',
        '  node [fontname="Helvetica", fontsize=10];',
        '  edge [fontname="Helvetica"];',
    ]
    lines.append('  "auth.User" [shape=box, style="rounded,filled", fillcolor="#f0f2f5", label="auth.User"];')
    for app_label in APPS:
        for model in apps.get_app_config(app_label).get_models():
            lines.append(node(model))
    for app_label in APPS:
        for model in apps.get_app_config(app_label).get_models():
            lines.extend(edges(model))
    lines.append("}")
    dot_path = HERE / "er_diagram.dot"
    dot_path.write_text("\n".join(lines) + "\n")
    print(f"Wrote {dot_path}")

    if shutil.which("dot"):
        for fmt in ("png", "pdf"):
            out = HERE / f"er_diagram.{fmt}"
            subprocess.run(["dot", f"-T{fmt}", "-Gdpi=160", str(dot_path), "-o", str(out)], check=True)
            print(f"Wrote {out}")
    else:
        print("Graphviz `dot` not found; install it to render PNG and PDF.")


if __name__ == "__main__":
    main()
