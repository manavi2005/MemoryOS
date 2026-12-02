from django.db import migrations


def mark_twins_simulated(apps, schema_editor):
    """Digital twins were created with the default platform, firecracker. They run no hypervisor at all."""
    Host = apps.get_model("fleet", "Host")
    Host.objects.filter(source="simulated").update(platform="simulated")


def unmark_twins(apps, schema_editor):
    Host = apps.get_model("fleet", "Host")
    Host.objects.filter(source="simulated", platform="simulated").update(platform="firecracker")


class Migration(migrations.Migration):

    dependencies = [
        ("fleet", "0006_host_platform"),
    ]

    operations = [
        migrations.RunPython(mark_twins_simulated, unmark_twins),
    ]
