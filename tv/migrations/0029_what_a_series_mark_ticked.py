import datetime

from django.db import migrations

# How long before its mark a tick can have been written by the same gesture: the
# episodes go in first, in one insert, and the mark straight after.
SAME_GESTURE = datetime.timedelta(seconds=10)


def claim(apps, schema_editor):
    """Point the episodes a season or series mark ticked back at the mark.

    A mark has recorded what it swept in only since tv.0013, and one made in a
    single tap — every series a media server reported watched — never did. It
    has to know them: narrowing who may read it takes them with it. They are the
    bare ticks under it, from the same source, written in the moments before it.
    Any other tick was somebody's own gesture and is left where it is.
    """
    watch = apps.get_model("tv", "TvWatch")
    marks = watch.objects.filter(episode__isnull=True, removed_at__isnull=True).exclude(
        show__isnull=True, season__isnull=True
    )
    for mark in marks.order_by("created_at", "pk").iterator():
        under = (
            {"episode__season_id": mark.season_id}
            if mark.season_id
            else {"episode__season__show_id": mark.show_id}
        )
        watch.objects.filter(
            user_id=mark.user_id,
            removed_at__isnull=True,
            swept_by__isnull=True,
            session__isnull=True,
            activity__isnull=True,
            rating__isnull=True,
            review="",
            source=mark.source,
            source_ref="",
            created_at__gte=mark.created_at - SAME_GESTURE,
            created_at__lte=mark.created_at,
            **under,
        ).update(swept_by=mark)


class Migration(migrations.Migration):
    dependencies = [("tv", "0028_who_may_read_a_series_mark")]

    operations = [migrations.RunPython(claim, migrations.RunPython.noop)]
