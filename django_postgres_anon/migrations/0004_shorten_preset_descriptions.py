from pathlib import PurePosixPath

from django.db import migrations

PREFIX = "Loaded from "


def shorten_preset_descriptions(apps, schema_editor):
    """anon_load_yaml stored the path of the file it loaded, which anon_dump copies: keep the file's name"""
    MaskingPreset = apps.get_model("django_postgres_anon", "MaskingPreset")
    presets = MaskingPreset.objects.using(schema_editor.connection.alias)
    for preset in presets.filter(description__startswith=PREFIX + "/"):
        name = PurePosixPath(preset.description[len(PREFIX) :]).name
        presets.filter(pk=preset.pk).update(description=PREFIX + name)


class Migration(migrations.Migration):
    dependencies = [
        ("django_postgres_anon", "0003_remove_unused_fields"),
    ]

    operations = [
        migrations.RunPython(
            shorten_preset_descriptions,
            migrations.RunPython.noop,
            hints={"model_name": "maskingpreset"},  # tells a database router which table this is about
        ),
    ]
