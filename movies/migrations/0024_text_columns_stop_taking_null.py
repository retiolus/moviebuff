"""Empty the text columns that used to hold NULL, then refuse it.

A column that stops accepting NULL cannot be altered while rows still hold one,
so the rows are emptied first and in the same migration: splitting the two would
leave a window where a deploy that ran half of it fails on the other half.
"""

from django.db import migrations, models


COLUMNS = [
    ("Movie", ["original_language", "budget", "runtime", "imdb_id"]),
    ("Watched", ["ap_object_id"]),
    ("CustomWatchlist", ["description"]),
]


def empty_the_nulls(apps, schema_editor):
    for model_name, fields in COLUMNS:
        model = apps.get_model("movies", model_name)
        for field in fields:
            model.objects.filter(**{f"{field}__isnull": True}).update(**{field: ""})


class Migration(migrations.Migration):
    dependencies = [
        ("movies", "0023_watched_source_watched_source_ref_and_more"),
    ]

    operations = [
        migrations.RunPython(empty_the_nulls, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="customwatchlist",
            name="description",
            field=models.TextField(blank=True, default=""),
        ),
        migrations.AlterField(
            model_name="movie",
            name="budget",
            field=models.TextField(blank=True, default=""),
        ),
        migrations.AlterField(
            model_name="movie",
            name="imdb_id",
            field=models.TextField(blank=True, default=""),
        ),
        migrations.AlterField(
            model_name="movie",
            name="original_language",
            field=models.TextField(blank=True, default=""),
        ),
        migrations.AlterField(
            model_name="movie",
            name="runtime",
            field=models.TextField(blank=True, default=""),
        ),
        migrations.AlterField(
            model_name="watched",
            name="ap_object_id",
            field=models.URLField(blank=True, default="", editable=False),
        ),
    ]
