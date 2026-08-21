"""Re-file the marks that said a run was under way.

A mark carrying ``watchState: progress`` used to be filed on the watched shelf,
because there were only two shelves to file it on. There are three now — a series
is only *watched* once every episode the catalogue announces has been seen — and
what a note said has not changed, only which shelf that word puts it on.

The word is worked out when an activity is saved, so only rows already stored need
putting right; everything arriving after this is filed by the new rule on the way
in. Reversible, and safe to run twice: it reads the note's own ``watchState`` and
writes what that word means, rather than guessing from what is stored.
"""

from django.db import migrations


def _refile(apps, _schema_editor, was, now):
    for name in ("FediActivity", "FediRemoteActivity"):
        apps.get_model("fedi", name).objects.filter(
            action=was, payload__object__watchState="progress"
        ).update(action=now)


def onto_its_own_shelf(apps, schema_editor):
    _refile(apps, schema_editor, "watched", "watching")


def back_onto_the_watched_shelf(apps, schema_editor):
    _refile(apps, schema_editor, "watching", "watched")


class Migration(migrations.Migration):
    dependencies = [("fedi", "0038_reread_for_series")]

    operations = [migrations.RunPython(onto_its_own_shelf, back_onto_the_watched_shelf)]
