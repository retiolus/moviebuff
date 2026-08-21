"""Re-file the runs a catalogue peer named in its own way.

``0039`` re-filed the marks that carried MovieBuff's own ``watchState`` field. A
NeoDB-shaped peer does not carry one: the standing rides in a ``relatedWith``
Status piece instead, and only ``note_action`` knows how to reach it. So those
rows kept the shelf they were filed on before there were three, and would have
kept it for good — an activity's shelf is worked out when it is saved, and a
stored one is saved again only if the peer edits it.

Read rather than guessed: each candidate note is handed to the same function the
live path uses, so this says exactly what an arriving copy of that note would say.
"""

from django.db import migrations


def _refile(apps, was, now):
    from fedi.cards import note_action

    for name in ("FediActivity", "FediRemoteActivity"):
        model = apps.get_model("fedi", name)
        moved = []
        for row in model.objects.filter(action=was).iterator():
            obj = (row.payload or {}).get("object")
            if isinstance(obj, dict) and note_action(obj) == now:
                moved.append(row.pk)
        model.objects.filter(pk__in=moved).update(action=now)


def onto_its_own_shelf(apps, schema_editor):
    _refile(apps, "watched", "watching")


def back_onto_the_watched_shelf(apps, schema_editor):
    _refile(apps, "watching", "watched")


class Migration(migrations.Migration):
    dependencies = [("fedi", "0039_refile_runs_under_way")]

    operations = [migrations.RunPython(onto_its_own_shelf, back_onto_the_watched_shelf)]
