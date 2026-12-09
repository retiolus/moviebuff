from django.db import migrations

# A title TMDB tags "hentai" but does not file under animation is not hentai.


def forwards(apps, schema_editor):
    model = apps.get_model("tv", "TvShow")
    tagged = model.objects.filter(sensitive_categories__contains=["hentai"], is_anime=False)
    tagged = tagged.exclude(genres=[])
    for row in tagged.only("pk", "genres", "sensitive_categories"):
        if "Animation" not in row.genres:
            row.sensitive_categories = [
                kind for kind in row.sensitive_categories if kind != "hentai"
            ]
            row.save(update_fields=["sensitive_categories"])


class Migration(migrations.Migration):
    dependencies = [
        ("tv", "0048_remove_adult"),
    ]

    operations = [
        migrations.RunPython(forwards, migrations.RunPython.noop),
    ]
