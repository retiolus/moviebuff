"""Re-file every episode mark that said how its series was going.

An episode is atomic, so its note has always travelled with ``watchState:
complete`` — and the shelf a mark lands on was read off that alone. A series
somebody had watched one episode of was therefore filed among the things they
had finished, and one they had given up on was filed there too, while the card
drawn from the very same note said "Watching" or "Dropped" beside the title: the
series' own standing rides in ``tv.stands``, and only the card was reading it.

The rule now reads it on both surfaces, so the marks already stored are read
again by it. Handed to the same function the live path uses, so a row says
exactly what an arriving copy of its note would say — and so running this twice
changes nothing the second time.
"""

from django.db import migrations

BATCH = 500


def by_the_series(apps, schema_editor):
    from fedi.cards import note_action

    for name in ("FediActivity", "FediRemoteActivity"):
        model = apps.get_model("fedi", name)
        refiled = []
        rows = model.objects.filter(payload__object__tv__has_key="stands")
        for row in rows.iterator():
            obj = (row.payload or {}).get("object")
            if not isinstance(obj, dict):
                continue
            action = note_action(obj)
            if action == row.action:
                continue
            row.action = action
            refiled.append(row)
            if len(refiled) >= BATCH:
                model.objects.bulk_update(refiled, ["action"])
                refiled.clear()
        if refiled:
            model.objects.bulk_update(refiled, ["action"])


class Migration(migrations.Migration):
    dependencies = [("fedi", "0040_refile_runs_a_catalogue_named")]

    operations = [
        # Nothing to undo: the rows hold what the rule says they hold, and the
        # reading this replaces could not tell a series from one of its episodes.
        migrations.RunPython(by_the_series, migrations.RunPython.noop),
    ]
