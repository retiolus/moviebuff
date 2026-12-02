from django.db import migrations


def known_from_the_flag(apps, schema_editor):
    """A title the old flag cleared is in no kind; one it raised waits for TMDB to say which."""
    apps.get_model("movies", "Movie").objects.filter(adult=False).update(sensitive_categories=[])


class Migration(migrations.Migration):

    dependencies = [
        ("movies", "0049_sensitive_categories"),
    ]

    operations = [
        migrations.RunPython(known_from_the_flag, migrations.RunPython.noop),
    ]
