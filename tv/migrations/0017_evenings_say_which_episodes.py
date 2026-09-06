"""Restate every evening already published, so it says which episodes it covered.

A run's note used to say that a season was under way and nothing else, which is
what every evening spent on that season said. The posts are on other servers and
only an ``Update`` reaches them, so the correction is published rather than
merely written here.

The real models and the real note builder are imported on purpose. A historical
model cannot build a note, and this has to publish exactly the note a fresh
evening publishes — a backfill that spelled the sentence its own way would leave
old posts saying the same thing in different words.
"""

from django.db import migrations


def say_which_episodes(apps, schema_editor):
    from tv.models import TvWatchSession
    from tv.signals import restate_watch_session

    runs = TvWatchSession.objects.exclude(activity__isnull=True)
    # Asked before anything is joined, and on this table's own columns alone.
    # Reading a run pulls every column the *live* catalogue models declare, and
    # on a database being built from nothing those include the ones later
    # migrations have not added yet — so the query below cannot be allowed to
    # run where there is nothing for it to find. A database that reaches this
    # point with no run to restate is a new one, and a new one has no post
    # anywhere that says the old sentence.
    if not runs.exists():
        return
    for run in runs.select_related("user", "activity", "show", "season", "episode").iterator():
        restate_watch_session(run)


class Migration(migrations.Migration):
    dependencies = [
        ("tv", "0016_one_open_run_per_series"),
    ]

    operations = [
        # Nothing to undo: a note that has said which episodes it covered has
        # said it, on every server holding it, and unsaying it would be one more
        # correction rather than one fewer.
        migrations.RunPython(say_which_episodes, migrations.RunPython.noop),
    ]
