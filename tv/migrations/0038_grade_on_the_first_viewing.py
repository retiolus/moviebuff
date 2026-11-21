"""Put each title's one rating and one review on the member's first viewing of it.

The series' counterpart of ``movies.0040``, for a series, a season or an episode:
where several of a member's viewings of one still standing carry a grade, the
rating and the review of the latest of them, with its spoiler warning, go to the
first and the others are left bare. Only the rows move: a note already published is
served as it was written, and nothing is sent.
"""

from django.db import migrations
from django.db.models import Count, F

FIRST = (F("watched_date").asc(nulls_first=True), "pk")
SUBJECT = ("user_id", "show_id", "season_id", "episode_id")


def grade_on_the_first_viewing(apps, schema_editor):
    TvWatch = apps.get_model("tv", "TvWatch")
    live = TvWatch.objects.filter(removed_at__isnull=True)
    rewatched = live.values(*SUBJECT).annotate(viewings=Count("pk")).filter(viewings__gt=1)
    for title in rewatched:
        subject = {column: title[column] for column in SUBJECT}
        move_the_grade_to_the_first(TvWatch, list(live.filter(**subject).order_by(*FIRST)))


def move_the_grade_to_the_first(model, rows):
    """Give ``rows[0]`` the grade of the latest graded row among ``rows``, and bare the rest."""
    graded = [row for row in rows if row.rating is not None or row.review]
    if not graded:
        return
    latest = graded[-1]
    rating, review, spoiler = latest.rating, latest.review, bool(latest.review and latest.spoiler)
    first, later = rows[0], [row.pk for row in rows[1:]]
    if (first.rating, first.review, first.spoiler) != (rating, review, spoiler):
        model.objects.filter(pk=first.pk).update(rating=rating, review=review, spoiler=spoiler)
    model.objects.filter(pk__in=later).exclude(rating__isnull=True, review="").update(
        rating=None, review="", spoiler=False
    )


class Migration(migrations.Migration):
    dependencies = [("tv", "0037_remember_viewings_taken_back")]

    operations = [migrations.RunPython(grade_on_the_first_viewing, migrations.RunPython.noop)]
