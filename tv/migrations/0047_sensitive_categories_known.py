from django.db import migrations


def known_from_the_flag(apps, schema_editor):
    """A title the old flag cleared is in no kind; one it raised waits for TMDB to say which."""
    apps.get_model("tv", "TvShow").objects.filter(adult=False).update(sensitive_categories=[])


class Migration(migrations.Migration):

    dependencies = [
        ("tv", "0046_sensitive_categories"),
    ]

    operations = [
        migrations.RunPython(known_from_the_flag, migrations.RunPython.noop),
    ]
