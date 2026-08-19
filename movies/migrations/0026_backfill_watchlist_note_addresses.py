"""Give a watchlist entry the address of the note its addition published.

``Watchlist`` started keeping it in 0025. Every row written before that
published a note all the same and then forgot where it went, so a member's
history offers nothing to open for an addition that was in fact announced to
every follower they had.

Written whole rather than generated: a data step added to a migration
``makemigrations`` has just written never runs on the dev mirror, which applies
the file the moment it appears. Re-runnable by design — a row that already
carries an address is left alone, and one whose note cannot be found is left
empty rather than guessed at.
"""

import re

from django.db import migrations

# What the addition's sentence and its movie tag both point at. Matched rather
# than rebuilt from settings: a note carries the address of the server that
# wrote it, which is not necessarily the one running this migration.
MOVIE_HREF = re.compile(r"/movies/details/(\d+)/")


def _movie_id_of(obj):
    """Return the film a note is about, read off its tag or its sentence."""
    places = [tag.get("href", "") for tag in obj.get("tag") or [] if isinstance(tag, dict)]
    places.append(obj.get("content") or "")
    for place in places:
        found = MOVIE_HREF.search(place or "")
        if found:
            return int(found.group(1))
    return None


def _is_watchlist_note(obj):
    """Say whether a note records putting a film on a watchlist.

    The field naming what a note records came later than the notes themselves,
    so a note without it is read the only other way there is — the sentence it
    opens with, which has always ended on those two words.
    """
    declared = obj.get("movieAction")
    if isinstance(declared, str):
        return declared.lower() == "watchlist"
    return "to watchlist" in (obj.get("content") or "")


def fill_addresses(apps, schema_editor):
    Watchlist = apps.get_model("movies", "Watchlist")
    FediActor = apps.get_model("fedi", "FediActor")
    FediActivity = apps.get_model("fedi", "FediActivity")

    rows = list(Watchlist.objects.filter(ap_object_id=""))
    if not rows:
        return

    actors = {
        actor.id: actor.user_id
        for actor in FediActor.objects.filter(user_id__in={row.user_id for row in rows})
    }
    if not actors:
        return

    # The latest note wins: a film taken off a watchlist and put back on is
    # announced again, and the row on the table now is the second addition.
    addresses = {}
    activities = FediActivity.objects.filter(
        actor_id__in=actors, type="Create", deleted_at__isnull=True
    ).order_by("id")
    for activity in activities.iterator():
        payload = activity.payload if isinstance(activity.payload, dict) else {}
        obj = payload.get("object")
        if not isinstance(obj, dict) or not obj.get("id") or not _is_watchlist_note(obj):
            continue
        movie_id = _movie_id_of(obj)
        if movie_id is not None:
            addresses[(actors[activity.actor_id], movie_id)] = obj["id"]

    for row in rows:
        address = addresses.get((row.user_id, row.movie_id))
        if address:
            Watchlist.objects.filter(pk=row.pk).update(ap_object_id=address)


class Migration(migrations.Migration):
    dependencies = [
        ("movies", "0025_watchlist_ap_object_id"),
        ("fedi", "0038_reread_for_series"),
    ]

    operations = [
        migrations.RunPython(fill_addresses, migrations.RunPython.noop),
    ]
