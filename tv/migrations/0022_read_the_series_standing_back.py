"""Read the series standing back out of the notes already received.

The column above arrives empty, and nothing refills it on its own: a mark is
written as it arrives, and a peer's old post is not sent again. So every mark
stored until now would have gone on saying nothing about the series it is part
of, and a peer who marked episodes and then gave the series up would have gone
on reading as somebody still watching it.

The word was never lost, only unfiled — it rides in the payload of the activity
that carried the note, which this server does keep. The two tables are tied by
the note's id, and the word is read out of the payload by the same function the
live path reads it with.

Kept apart from the column it fills, as its counterparts are: adding a column
and filling it are two things that can be applied at different times, and this
one is safe to run again.
"""

from django.db import migrations

BATCH = 500


def _fill(Mark, said):
    """Write one batch of note id to series standing onto the marks that want it."""
    filled = []
    for mark in Mark.objects.filter(ap_id__in=list(said), stands="").iterator():
        mark.stands = said[mark.ap_id]
        filled.append(mark)
    if filled:
        Mark.objects.bulk_update(filled, ["stands"])


def out_of_the_notes(apps, schema_editor):
    from fedi.services.tv import stands_of

    Activity = apps.get_model("fedi", "FediRemoteActivity")
    Mark = apps.get_model("tv", "FediRemoteTvReview")

    said = {}
    carrying = Activity.objects.exclude(object_id="").filter(
        payload__object__tv__has_key="stands"
    )
    for row in carrying.iterator():
        payload = row.payload if isinstance(row.payload, dict) else {}
        obj = payload.get("object")
        if not isinstance(obj, dict):
            continue
        stands = stands_of(obj)
        if not stands:
            continue
        said[row.object_id] = stands
        if len(said) >= BATCH:
            _fill(Mark, said)
            said.clear()
    if said:
        _fill(Mark, said)


class Migration(migrations.Migration):
    dependencies = [("tv", "0021_remote_mark_says_where_the_series_stands")]

    operations = [
        # Nothing to undo: the column goes with the migration that adds it.
        migrations.RunPython(out_of_the_notes, migrations.RunPython.noop),
    ]
