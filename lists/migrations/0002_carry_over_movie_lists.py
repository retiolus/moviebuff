"""Carry every list kept by the movies app over to this one, under the same ids.

The same ids, so an address bookmarked under the old pages lands on the same
list. The lists were readable by their maker alone, so they arrive private; the
other accounts the old table named had every right their maker had, so they
arrive as editors. Entries keep the order they were added in.
"""

from django.core.management.color import no_style
from django.db import migrations

PRIVATE = "direct"
EDITOR = "editor"


def carry_over(apps, schema_editor):
    CustomWatchlist = apps.get_model("movies", "CustomWatchlist")
    CustomWatchlistItem = apps.get_model("movies", "CustomWatchlistItem")
    List = apps.get_model("lists", "List")
    ListEntry = apps.get_model("lists", "ListEntry")
    ListMember = apps.get_model("lists", "ListMember")

    for old in CustomWatchlist.objects.all().order_by("pk"):
        List.objects.create(
            pk=old.pk,
            owner_id=old.created_by_id,
            title=old.name[:255],
            description=old.description,
            visibility=PRIVATE,
        )
        # auto_now_add would stamp the day of the migration.
        List.objects.filter(pk=old.pk).update(created_at=old.created_at)
        for user_id in old.users.exclude(pk=old.created_by_id).values_list("pk", flat=True):
            ListMember.objects.create(list_id=old.pk, user_id=user_id, role=EDITOR)

        seen = set()
        items = CustomWatchlistItem.objects.filter(watchlist=old).order_by("added_date", "pk")
        for item in items:
            if item.movie_id in seen:
                continue
            seen.add(item.movie_id)
            entry = ListEntry.objects.create(
                list_id=old.pk,
                movie_id=item.movie_id,
                added_by_id=item.added_by_id,
                position=len(seen) - 1,
            )
            ListEntry.objects.filter(pk=entry.pk).update(added_at=item.added_date)

    # Rows written with explicit ids leave PostgreSQL's sequence where it was,
    # and the next list anybody made would collide with one carried over here.
    connection = schema_editor.connection
    with connection.cursor() as cursor:
        for statement in connection.ops.sequence_reset_sql(no_style(), [List]):
            cursor.execute(statement)


class Migration(migrations.Migration):
    dependencies = [
        ("lists", "0001_lists_of_films_and_series"),
        ("movies", "0031_a_film_in_each_language"),
    ]

    operations = [
        migrations.RunPython(carry_over, migrations.RunPython.noop),
    ]
