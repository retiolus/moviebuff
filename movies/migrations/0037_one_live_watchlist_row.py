"""Leave each member one live watchlist row per film, before the database insists on it.

The oldest live row stays; any later live duplicate is marked taken off, as the
member's own history would show it, rather than destroyed: its note was published
and may still be read.
"""

from django.db import migrations
from django.db.models import Count
from django.utils import timezone


def keep_the_oldest_live_row(apps, schema_editor):
    Watchlist = apps.get_model("movies", "Watchlist")
    live = Watchlist.objects.filter(removed_at__isnull=True)
    doubled = live.values("user_id", "movie_id").annotate(rows=Count("pk")).filter(rows__gt=1)
    now = timezone.now()
    for pair in doubled:
        rows = live.filter(user_id=pair["user_id"], movie_id=pair["movie_id"]).order_by("pk")
        later = list(rows.values_list("pk", flat=True)[1:])
        Watchlist.objects.filter(pk__in=later).update(removed_at=now)


class Migration(migrations.Migration):
    dependencies = [("movies", "0036_watched_spoiler")]

    operations = [migrations.RunPython(keep_the_oldest_live_row, migrations.RunPython.noop)]
