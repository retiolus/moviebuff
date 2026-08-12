from django.db import migrations


def expand_rewatch_counts(apps, schema_editor):
    """Turn a rewatch counter into the viewings it stood for.

    The counter never recorded when the other viewings happened, so the extra
    entries carry the only date we know. The rating and the review stay on the
    entry that actually holds them.
    """
    Watched = apps.get_model("movies", "Watched")
    extras = []
    for entry in Watched.objects.filter(rewatch_count__gt=1).iterator():
        extras.extend(
            Watched(
                user_id=entry.user_id,
                movie_id=entry.movie_id,
                watched_date=entry.watched_date,
                rewatch_count=1,
                rating=None,
                review="",
            )
            for _ in range(entry.rewatch_count - 1)
        )
    Watched.objects.bulk_create(extras, batch_size=500)


def collapse_into_rewatch_counts(apps, schema_editor):
    """Fold a member's viewings of a movie back into one counted entry."""
    Watched = apps.get_model("movies", "Watched")
    seen = {}
    for entry in Watched.objects.order_by("user_id", "movie_id", "-watched_date", "-pk"):
        key = (entry.user_id, entry.movie_id)
        kept = seen.get(key)
        if kept is None:
            seen[key] = entry
            continue
        kept.rewatch_count += 1
        if kept.rating is None and entry.rating is not None:
            kept.rating = entry.rating
        if not kept.review and entry.review:
            kept.review = entry.review
        kept.save(update_fields=["rewatch_count", "rating", "review"])
        entry.delete()


class Migration(migrations.Migration):
    dependencies = [
        ("movies", "0015_alter_movie_release_date"),
    ]

    operations = [
        migrations.RunPython(expand_rewatch_counts, collapse_into_rewatch_counts),
        migrations.RemoveField(model_name="watched", name="rewatch_count"),
        migrations.AlterModelOptions(
            name="watched",
            options={"ordering": ["-watched_date", "-pk"]},
        ),
    ]
