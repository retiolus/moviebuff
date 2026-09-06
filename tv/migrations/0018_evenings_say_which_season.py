"""Restate every evening again, so it says which season, and how the season goes.

Two corrections in one pass, because both are the same `Update` to the same
posts. The stretches are written in the notation the site writes an episode in
everywhere — "S01E06–E07" rather than "episodes 6 and 7", which left a reader
asking which season, since the line carrying it names the series and nothing
else. And an evening of one episode now says where the season it belongs to
stands, which is what a card puts its badge beside: "Watched" next to a series
title reads as a series somebody finished.

The real models and the real note builder are imported on purpose, as in
`0017`: a historical model cannot build a note, and this has to publish exactly
the note a fresh evening publishes.
"""

from django.db import migrations


def say_which_season(apps, schema_editor):
    from tv.models import TvWatchSession
    from tv.signals import restate_watch_session

    runs = TvWatchSession.objects.exclude(activity__isnull=True)
    # Asked first, on this table's own columns and with nothing joined — for the
    # reason `0017` gives at length. A database being built from nothing must
    # never reach a join that selects columns a later migration has not added.
    if not runs.exists():
        return
    for run in runs.select_related("user", "activity", "show", "season", "episode").iterator():
        restate_watch_session(run)


class Migration(migrations.Migration):
    dependencies = [
        ("tv", "0017_evenings_say_which_episodes"),
    ]

    operations = [
        # Nothing to undo: a post that has said which season it was about has
        # said it, on every server holding it.
        migrations.RunPython(say_which_season, migrations.RunPython.noop),
    ]
