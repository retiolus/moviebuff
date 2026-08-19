"""Empty the profile text columns that used to hold NULL, then refuse it.

The movies side does the same thing for the same reason — see
``movies/migrations/0024_text_columns_stop_taking_null``.
"""

from django.db import migrations, models


def empty_the_nulls(apps, schema_editor):
    profile = apps.get_model("users", "UserProfile")
    for field in ("gravatar_slug", "avatar_url"):
        profile.objects.filter(**{f"{field}__isnull": True}).update(**{field: ""})


def let_the_alter_through(apps, schema_editor):
    """Settle what the fill above left pending, so the columns can be altered.

    PostgreSQL refuses to alter a table that still has trigger events waiting,
    and updating a row carrying a deferred foreign key leaves exactly that — so
    filling the nulls and then forbidding them failed on the one database that
    had any. Settled here rather than by splitting the migration in two: a
    deploy that ran half of this would fail on the other half, which is what
    keeping the steps together is for.
    """
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute("SET CONSTRAINTS ALL IMMEDIATE")


class Migration(migrations.Migration):
    dependencies = [
        ("users", "0007_userprofile_display_name_userprofile_summary_and_more"),
    ]

    operations = [
        migrations.RunPython(empty_the_nulls, migrations.RunPython.noop),
        migrations.RunPython(let_the_alter_through, migrations.RunPython.noop),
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
