from pathlib import PurePosixPath

from django.db import migrations

PREFIX = "Loaded from "


def shorten_preset_descriptions(apps, schema_editor):
    """anon_load_yaml stored the path of the file it loaded, which anon_dump copies: keep the file's name"""
    MaskingPreset = apps.get_model("django_postgres_anon", "MaskingPreset")
    for preset in MaskingPreset.objects.filter(description__startswith=PREFIX + "/"):
        preset.description = PREFIX + PurePosixPath(preset.description[len(PREFIX) :]).name
        preset.save(update_fields=["description"])


class Migration(migrations.Migration):
    dependencies = [
        ("django_postgres_anon", "0003_remove_unused_fields"),
    ]

    operations = [
        migrations.RunPython(shorten_preset_descriptions, migrations.RunPython.noop),
    ]
