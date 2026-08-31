"""Let the database hold what an evening is: one open run per member and series.

Which run a tick joins was decided by comparing timestamps — a run whose last tick
fell inside the window was the open one — and a comparison is not something a
database can hold anybody to. Two ticks arriving at the same instant both read
"nothing open" and both opened a run, so one sitting became two posts. A column
saying whether a run is still taking ticks, and a partial uniqueness on it, is
what makes that impossible rather than unlikely.

Rows already here are closed where the window has plainly shut, and where a member
and series somehow hold more than one open run the newest keeps the place: it is
the one the next tick would have joined anyway.
"""

from datetime import timedelta

from django.conf import settings
from django.db import migrations, models
from django.utils import timezone


def close_the_runs_that_are_over(apps, schema_editor):
    """Leave exactly one run open per member and series, and only a live one."""
    TvWatchSession = apps.get_model("tv", "TvWatchSession")
    # Three hours, as tv.services.BINGE_WINDOW has it. Written out rather than
    # imported: a migration says what happened on the day it ran, and must not
    # change meaning because the window is retuned later.
    TvWatchSession.objects.filter(
        closed_at__isnull=True, last_tick_at__lt=timezone.now() - timedelta(hours=3)
    ).update(closed_at=models.F("last_tick_at"))
    seen = set()
    for run in TvWatchSession.objects.filter(closed_at__isnull=True).order_by(
        "-last_tick_at", "-pk"
    ):
        if (run.user_id, run.series_id) in seen:
            TvWatchSession.objects.filter(pk=run.pk).update(closed_at=run.last_tick_at)
        else:
            seen.add((run.user_id, run.series_id))


class Migration(migrations.Migration):
    dependencies = [
        ("fedi", "0040_refile_runs_a_catalogue_named"),
        ("tv", "0015_tvwatch_removed_at"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="tvwatchsession",
            name="closed_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        # Nothing to undo on the way back: a closed run reads as a run whose
        # window has shut, which is what it is, and the column goes with the field.
        migrations.RunPython(close_the_runs_that_are_over, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="tvwatchsession",
            constraint=models.UniqueConstraint(
                condition=models.Q(("closed_at__isnull", True)),
                fields=("user", "series"),
                name="uniq_tv_watch_session_open",
            ),
        ),
    ]
