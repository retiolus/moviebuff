"""Have the seasons left holding no translation read again when next opened.

A season holding ``{}`` counts as translated, so nothing asks TMDB about it again,
and that is also what a read TMDB refused in another language wrote over the
translations of the season and of each of its episodes. The two cannot be told
apart afterwards. ``None`` is what has a season read again when it is opened, with
its episodes, so only the season is touched; one that really has no translation
costs a single read and goes back to ``{}``.

Safe to run again.
"""

from django.db import migrations


def read_again(apps, schema_editor):
    TvSeason = apps.get_model("tv", "TvSeason")
    TvSeason.objects.filter(translations={}).update(translations=None)


class Migration(migrations.Migration):
    dependencies = [("tv", "0030_tmdb_seasons_numbering")]

    operations = [
        # What the seasons held cannot be restored, and is read back from TMDB anyway.
        migrations.RunPython(read_again, migrations.RunPython.noop),
    ]
