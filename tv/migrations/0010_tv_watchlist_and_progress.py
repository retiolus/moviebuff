"""Split the one shelf column into the two axes a member's standing really has.

``TvShelf.state`` held an intention ("I mean to watch this") and a fact ("this is
how far I got") in the same column, so the two could never be true at once — a
series watched to the end could not also be set aside to rewatch. Films never had
that problem: ``movies.Watchlist`` and ``movies.Watched`` are two tables. This
brings the series back to that shape.

``TvShelf`` becomes :class:`~tv.models.TvProgress`, keeping its rows, its ids and
the notes they published. The ``watchlist`` rows move out to the new
:class:`~tv.models.TvWatchlist`, carrying their federation columns with them so
the note each one published stays reachable and is neither rewritten nor deleted.

Two things are dropped on the way. ``rating`` and ``review`` sat on the shelf
where no code path ever wrote them while the federation read them onto the wire;
a grade is said about a viewing, and ``TvWatch`` is where a viewing lives. And the
``episode`` column goes: an episode is seen or it is not, and no interface ever
offered a standing on one, so any row holding one arrived through a raw POST or an
import and says nothing a viewing does not already say better.
"""

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models

import tv.models


def move_watchlist_rows(apps, schema_editor):
    """Carry the intentions out of the progress table, notes and all."""
    TvProgress = apps.get_model("tv", "TvProgress")
    TvWatchlist = apps.get_model("tv", "TvWatchlist")
    for row in TvProgress.objects.filter(state="watchlist", episode__isnull=True):
        TvWatchlist.objects.create(
            user_id=row.user_id,
            show_id=row.show_id,
            season_id=row.season_id,
            added_date=row.created_at,
            fedi_review_uuid=row.fedi_review_uuid,
            ap_object_id=row.ap_object_id,
            activity_id=row.activity_id,
        )
    # Deleted through the queryset: the receivers are not loaded for a historical
    # model, so nothing here reaches anybody's server. The note the row published
    # is now the watchlist row's, and stays where it was said.
    TvProgress.objects.filter(state="watchlist").delete()
    # A standing filed against an episode has no column to land in and nothing to
    # say — the viewing under it already says it was seen.
    TvProgress.objects.filter(episode__isnull=False).delete()


def unmove_watchlist_rows(apps, schema_editor):
    """Put the intentions back in the one column, for a rollback."""
    TvProgress = apps.get_model("tv", "TvProgress")
    TvWatchlist = apps.get_model("tv", "TvWatchlist")
    for row in TvWatchlist.objects.all():
        TvProgress.objects.create(
            user_id=row.user_id,
            show_id=row.show_id,
            season_id=row.season_id,
            state="watchlist",
            fedi_review_uuid=row.fedi_review_uuid,
            ap_object_id=row.ap_object_id,
            activity_id=row.activity_id,
        )
    TvWatchlist.objects.all().delete()


class Migration(migrations.Migration):
    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("fedi", "0001_initial"),
        ("tv", "0009_tvalias"),
    ]

    operations = [
        # --- The rename, before anything reads the new name -------------------
        migrations.RenameModel(old_name="TvShelf", new_name="TvProgress"),
        migrations.AlterField(
            model_name="tvprogress",
            name="user",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="tv_progress",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AlterField(
            model_name="tvprogress",
            name="show",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="progress_entries",
                to="tv.tvshow",
            ),
        ),
        migrations.AlterField(
            model_name="tvprogress",
            name="season",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="progress_entries",
                to="tv.tvseason",
            ),
        ),
        # --- The new axis ------------------------------------------------------
        migrations.CreateModel(
            name="TvWatchlist",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("added_date", models.DateTimeField(auto_now_add=True)),
                ("fedi_review_uuid", models.UUIDField(blank=True, editable=False, null=True)),
                ("ap_object_id", models.URLField(blank=True, default="", editable=False)),
                (
                    "activity",
                    models.ForeignKey(
                        blank=True,
                        editable=False,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="fedi.fediactivity",
                    ),
                ),
                (
                    "season",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="watchlist_entries",
                        to="tv.tvseason",
                    ),
                ),
                (
                    "show",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="watchlist_entries",
                        to="tv.tvshow",
                    ),
                ),
                (
                    "user",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="tv_watchlist",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={"ordering": ["-added_date", "-pk"]},
            bases=(tv.models.SubjectMixin, models.Model),
        ),
        # ``added_date`` is auto_now_add, which would stamp every carried row with
        # today. The move needs to write the day the member actually said it.
        migrations.AlterField(
            model_name="tvwatchlist",
            name="added_date",
            field=models.DateTimeField(),
        ),
        migrations.RunPython(move_watchlist_rows, unmove_watchlist_rows),
        migrations.AlterField(
            model_name="tvwatchlist",
            name="added_date",
            field=models.DateTimeField(auto_now_add=True),
        ),
        migrations.AddConstraint(
            model_name="tvwatchlist",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("season__isnull", True), ("show__isnull", False)),
                    models.Q(("season__isnull", False), ("show__isnull", True)),
                    _connector="OR",
                ),
                name="tv_watchlist_one_container",
            ),
        ),
        migrations.AddConstraint(
            model_name="tvwatchlist",
            constraint=models.UniqueConstraint(
                condition=models.Q(("show__isnull", False)),
                fields=("user", "show"),
                name="uniq_tv_watchlist_show",
            ),
        ),
        migrations.AddConstraint(
            model_name="tvwatchlist",
            constraint=models.UniqueConstraint(
                condition=models.Q(("season__isnull", False)),
                fields=("user", "season"),
                name="uniq_tv_watchlist_season",
            ),
        ),
        # --- What the progress table sheds, now that the rows have moved -------
        migrations.RemoveConstraint(model_name="tvprogress", name="tv_shelf_one_subject"),
        migrations.RemoveConstraint(model_name="tvprogress", name="tv_shelf_rating_range"),
        migrations.RemoveConstraint(model_name="tvprogress", name="uniq_tv_shelf_show"),
        migrations.RemoveConstraint(model_name="tvprogress", name="uniq_tv_shelf_season"),
        migrations.RemoveConstraint(model_name="tvprogress", name="uniq_tv_shelf_episode"),
        migrations.RemoveField(model_name="tvprogress", name="episode"),
        migrations.RemoveField(model_name="tvprogress", name="rating"),
        migrations.RemoveField(model_name="tvprogress", name="review"),
        migrations.AlterField(
            model_name="tvprogress",
            name="state",
            field=models.CharField(
                choices=[
                    ("watching", "Watching"),
                    ("watched", "Watched"),
                    ("dropped", "Dropped"),
                ],
                max_length=10,
            ),
        ),
        migrations.AddConstraint(
            model_name="tvprogress",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("season__isnull", True), ("show__isnull", False)),
                    models.Q(("season__isnull", False), ("show__isnull", True)),
                    _connector="OR",
                ),
                name="tv_progress_one_container",
            ),
        ),
        migrations.AddConstraint(
            model_name="tvprogress",
            constraint=models.UniqueConstraint(
                condition=models.Q(("show__isnull", False)),
                fields=("user", "show"),
                name="uniq_tv_progress_show",
            ),
        ),
        migrations.AddConstraint(
            model_name="tvprogress",
            constraint=models.UniqueConstraint(
                condition=models.Q(("season__isnull", False)),
                fields=("user", "season"),
                name="uniq_tv_progress_season",
            ),
        ),
    ]
