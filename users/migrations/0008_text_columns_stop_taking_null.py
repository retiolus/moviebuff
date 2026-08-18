"""Empty the profile text columns that used to hold NULL, then refuse it.

The movies side does the same thing for the same reason — see
``movies/migrations/0024_text_columns_stop_taking_null``.
"""

from django.db import migrations, models


def empty_the_nulls(apps, schema_editor):
    profile = apps.get_model("users", "UserProfile")
    for field in ("gravatar_slug", "avatar_url"):
        profile.objects.filter(**{f"{field}__isnull": True}).update(**{field: ""})


class Migration(migrations.Migration):
    dependencies = [
        ("users", "0007_userprofile_display_name_userprofile_summary_and_more"),
    ]

    operations = [
        migrations.RunPython(empty_the_nulls, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="userprofile",
            name="avatar_url",
            field=models.URLField(blank=True, default=""),
        ),
        migrations.AlterField(
            model_name="userprofile",
            name="gravatar_slug",
            field=models.CharField(blank=True, default="", max_length=255),
        ),
    ]
